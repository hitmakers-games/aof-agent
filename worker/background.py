"""One durable task at a time, independent of the conversational worker."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import time
import threading

from coding import queue
from coding.publish import qa_gap, result as read_result
from developer.session import workspace
from developer import delivery as handoff, maintenance, game_runner
from repositories.github_app import AccessError
from developer.jira import Jira
from gateway import agent_memory, decisions, delegation, jira_intake, recall, reports, work
from gateway.agent_memory import context
from gateway.redaction import redact
from telegram.storage import connect, put, setting
from worker.chat import model_reply
from worker.run import TaskCancelled, TaskError
from worker.outcome import verify
from worker import risk
from worker.instructions import instructions as task_instructions


def product_context():
    docs = {}
    for path in ('product.md','do-not-fix.md'):
        try:
            doc = agent_memory.read('md-aof', path)
            if len(doc['text'].encode()) > 24000:
                raise ValueError('Read the full document via memory.')
            docs[path] = {'sha':doc['sha'], 'text':doc['text']}
        except (AccessError, OSError, ValueError, KeyError):
            docs[path] = 'Read md-aof/'+path+' via memory.read before relying on it.'
    return docs


def assignment_context(db, item):
    jira = Jira()
    issue = jira_intake.current_issue(db, jira, item)
    if not issue:
        return None
    reports.route(db, jira, issue, item)
    fields = issue['fields']
    route = delegation.request(jira, fields)
    target = 'master' if route else handoff.target(fields)
    return {'route':route, 'target':target, 'fingerprint':decisions.scope(fields,target),
            'comments':[redact(jira_intake.text(comment['body']))[:2000]
                        for comment in fields.get('comment', {}).get('comments', [])[-12:]],
            'attachments':[{k:f.get(k) for k in ('id','filename','mimeType','size')}
                           for f in fields.get('attachment', [])]}


def advance(db, item, destination):
    try:
        return jira_intake.transition(db,item,destination)
    except (OSError,ValueError,KeyError):
        # A tracker outage must not replay publication or lose verified PRs.
        print('Jira status update unconfirmed',flush=True)
        return False


def process(item):
    db=connect('/unused')
    try:
        auto = jira_intake.automatic(item)
        details = {}
        if auto:
            try:
                details = assignment_context(db, item)
            except ValueError as error:
                queue.finish(db,item,'blocked',redact(str(error)))
                return
            except (OSError, KeyError):
                details = None
            if details is None:
                queue.finish(db,item,'awaiting_approval','Waiting for Jira to confirm assignment and scope.')
                return
        route = details.pop('route',None)
        if route and route['action']=='deploy':
            from operations.delegated import launch
            launch(db,item,route)
            return
        item['maintenance'] = route
        publish = auto and (bool(route) or handoff.enabled())
        track = publish and not route and os.environ.get('AOF_GAME_RUNNER')=='true'
        if track:
            advance(db,item,'3')
        approved = None
        if publish:
            item['decision_scope'] = details.pop('fingerprint')
            approved = decisions.approved(db,item,item['decision_scope'])
            item['approved_proposal'] = approved
            details.update(approved_proposal=approved, product_documents=product_context())
        if auto:
            with db:
                put(db,'base:'+item['run_id'],details['target'])
        actor=0 if auto else item['approved_by']
        chat=0 if auto else int(setting(db,'work-chat:'+item['id'],str(item['requester_id'] or actor)))
        root=workspace(actor,chat,item['id'])
        queue.checkpoint(db,item,queue.LOCAL_GAME if publish and not route else
                         'Checking the current issue and affected repositories')
        delivery=setting(db,'work-delivery:'+item['id'],'changes' if json.loads(item['repositories']) else 'answer')
        if item.get('maintenance'):
            maintenance.prepare(db,item,root)
        instructions = task_instructions(auto,publish,item.get('maintenance'))
        prompt=instructions+(
            'Earlier attempts are evidence only. Current scope and permissions replace earlier instructions. '
            'Check existing files and effects before continuing. Never replay an uncertain write.\n'
        )+json.dumps({'shared':context(), 'attempts':recall.attempts(db,item),'issue':item['issue_key'],**details,
              'title':redact(item['title']),'request':redact(item['description']),
              'repositories':json.loads(item['repositories']),'workspace':str(root),
              'expected_delivery':delivery,
              'previous_result':recall.excerpt(item.get('result'),1200),'previous_checkpoint':recall.excerpt(item.get('checkpoint'),500)},ensure_ascii=False)
        schema=json.loads((Path(__file__).resolve().parent.parent/'coding/result.schema.json').read_text())
        if publish:
            risk.extend(schema)

        def review_qa(response):
            if setting(db,'request-operation:'+item['id']):
                return None  # The detached job is waiting for this worker to finish.
            if publish:
                try:
                    response, proposal = risk.parse(response, approved)
                except TaskError as error:
                    return str(error)
                if proposal:
                    return None
            report = read_result(response)
            gap = qa_gap(report)
            if publish and not gap and report['outcome']=='completed':
                try:
                    handoff.proof(db,item,root)
                except ValueError as error:
                    return str(error)
            return gap

        if queue.cancelled(db,item):
            raise TaskCancelled('Assignment changed before work started')
        result=model_reply(prompt,db=db,actor=actor,chat_id=chat,request_id=item['id'],work_id=item['id'],
            jira_run=item['run_id'] if auto else None,
            model_options=item['model_options'],cancelled=lambda:queue.cancelled(db,item),
            review_qa=review_qa if delivery in {'changes','published'} else None,
            output_schema=schema)
        if publish:
            result, proposal = risk.parse(result, approved)
            if proposal:
                current = assignment_context(db,item)
                if not current or current['route']!=route or current['fingerprint']!=item['decision_scope']:
                    queue.finish(db,item,'awaiting_approval','Jira changed during risk assessment.')
                    return
                queue.finish(db,item,'awaiting_decision',decisions.question(item['issue_key'],proposal),
                             proposal=proposal)
                return
        state,summary=verify(db,item,result)
        links = []
        if publish and state == 'completed':
            def record(link):
                links.append(link)
                with db:
                    current = work.get(db,item['id'],lock=True)
                    saved = list(dict.fromkeys(json.loads(current['pull_requests'])+links))
                    db.execute('UPDATE work_items SET pull_requests=? WHERE id=?',(json.dumps(saved),item['id']))
            try:
                queue.checkpoint(db,item,'Publishing verified changes')
                handoff.publish(db,item,root,Jira(),record)
                if not links:
                    raise ValueError('No verified PR returned.')
                state = 'ready_for_review'
                if track and not advance(db,item,'10005'):
                    summary = 'Не удалось подтвердить статус MR/Review в Jira. '+summary
            except (ValueError, TaskError, AccessError, OSError, KeyError) as error:
                state = 'blocked'
                summary += '\nPublication incomplete. ' + (str(error) if isinstance(error,(ValueError,TaskError,AccessError)) else 'Check Jira and GitHub availability.')
            summary += ''.join('\n'+link for link in links)
        elif auto and state == 'completed':
            try:
                confirmed = assignment_context(db, item)
            except (OSError, ValueError, KeyError):
                confirmed = None
            # Retry only the read if Jira is late or unavailable. Never run the
            # model twice just to verify work it has already finished.
            state='ready_for_review' if confirmed else 'checking_jira'
        queue.finish(db,item,state,redact(summary),links)
    except TaskCancelled:
        queue.finish(db,item,'cancelled','Stopped. Workspace and published changes were preserved.')
    except TaskError as error:
        queue.finish(db,item,'failed',redact(str(error))+' Workspace preserved.')
    except (ValueError, AccessError) as error:
        queue.finish(db,item,'blocked',redact(str(error))[:800])
    except Exception as error:
        print('Background task failed: '+type(error).__name__,flush=True)
        queue.finish(db,item,'failed','Work stopped. The task and working files are preserved.')
    finally:
        db.close()


def release_preview(owner):
    db = connect('/unused')
    try:
        game_runner.cleanup(db, owner)
    except Exception as error:
        print('Preview cleanup pending: '+type(error).__name__, flush=True)
    finally:
        db.close()


def main():
    os.umask(0o077)
    with open('/workspace/.background.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        from worker.check_sandbox import check
        check()
        db=connect('/unused')
        queue.recover(db)
        configured = Path('/run/secrets/jira/credentials.json').exists()
        auto = configured and os.environ.get('AOF_JIRA_AUTOSTART') == 'true'
        if configured:
            threading.Thread(target=jira_intake.follow,args=(auto,),daemon=True).start()
        with ThreadPoolExecutor(max_workers=1) as pool:
            running=set()
            cluster = os.environ.get('AOF_GAME_RUNNER') == 'true'
            retry_at = 0
            while True:
                running={future for future in running if not future.done()}
                if not running:
                    owner = setting(db, game_runner.CLEANUP) if cluster else None
                    if owner and time.monotonic() >= retry_at:
                        running.add(pool.submit(release_preview,owner))
                        retry_at = time.monotonic() + 30
                    else:
                        item=queue.claim(db,jira=auto)
                        if item:
                            retry_at = 0
                            running.add(pool.submit(process,item))
                queue.heartbeat(db)
                Path('/tmp/executor-ready').touch()
                time.sleep(1)


if __name__=='__main__':main()
