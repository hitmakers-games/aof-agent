// One credential-free browser per isolated preview. Never accept a target URL,
// browser script, filesystem path or account from a ticket.
const http = require('node:http');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { chromium } = require('playwright-core');

const origin = 'http://localhost:8080';
const sizes = { desktop: {width: 1280, height: 800}, mobile: {width: 390, height: 844} };
const limit = 20 * 1024 * 1024;

function valid(step, size) {
  if (!step || typeof step !== 'object' || Array.isArray(step)) return false;
  const keys = Object.keys(step).sort().join(',');
  switch (step.action) {
    case 'open':
      return (keys === 'action,viewport' || (keys === 'action,renderer,viewport' && ['auto','canvas'].includes(step.renderer)))
        && ['mobile','desktop'].includes(step.viewport);
    case 'manual':
      return keys === 'action,hero' && typeof step.hero === 'string' && /^[A-Za-z0-9_-]{1,100}$/.test(step.hero);
    case 'click':
      return keys === 'action,x,y' && size && Number.isInteger(step.x) && Number.isInteger(step.y)
        && step.x >= 0 && step.x < size.width && step.y >= 0 && step.y < size.height;
    case 'wait':
      return keys === 'action,ms' && Number.isInteger(step.ms) && step.ms > 0 && step.ms <= 10000;
    case 'snapshot':
    case 'reload':
    case 'finish':
      return keys === 'action';
    default:
      return false;
  }
}

async function start(run, host = '127.0.0.1') {
  if (!/^[a-f0-9]{32}$/.test(run)) throw Error('A preview needs one run ID');
  let browser;
  let context, page, size, dir, busy = false, timer, recording;
  async function close() {
    clearTimeout(timer);
    try { await context?.close(); }
    finally {
      context = page = size = undefined;
      if (dir) await fs.rm(dir, {recursive: true, force: true});
      dir = undefined;
    }
  }
  async function perform(step) {
    if (step.action === 'open') {
      await close();
      await browser?.close();
      browser = await chromium.launch({chromiumSandbox:true, args: step.renderer === 'canvas'
        ? ['--disable-webgl'] : ['--enable-unsafe-swiftshader']});
      size = sizes[step.viewport];
      dir = await fs.mkdtemp(path.join(os.tmpdir(), 'aof-capture-'));
      context = await browser.newContext({viewport: size, recordVideo: {dir, size},
        serviceWorkers: 'block', acceptDownloads: false, locale: 'ru-RU'});
      await context.route('**/*', route => {
        const url = new URL(route.request().url());
        return url.origin === origin ? route.continue() : route.abort();
      });
      await context.routeWebSocket('**/*', socket => {
        if (new URL(socket.url()).origin === 'ws://localhost:8080') socket.connectToServer();
        else socket.close();
      });
      page = await context.newPage();
      context.on('page', popup => popup.close().catch(() => {}));
      page.setDefaultTimeout(15000);
      const response = await page.goto(origin, {waitUntil:'domcontentloaded'});
      if (!response?.ok()) throw Error('Preview unavailable');
      timer = setTimeout(() => close().catch(() => {}), 180000);
    } else if (step.action === 'finish') {
      const video = page.video();
      await context.close();
      const file = await video.path();
      if ((await fs.stat(file)).size > limit) throw Error('Recording too large');
      const clip = await fs.readFile(file);
      await close();
      recording = clip;
      return clip;
    } else if (step.action === 'manual') {
      // Exercise the real Phaser help renderer without buying a progression-gated hero.
      const res = await context.request.post(origin+'/api/security/registerTrial', {
        headers:{Origin:origin}, maxRedirects:0,
        form:{characterAndCompanion:'WOMAN_COMPANION_2',domain:origin,lang:'RU'}
      });
      if (!res.ok()) throw Error('Trial registration failed');
      await page.goto(origin+'/?lang=ru',{waitUntil:'domcontentloaded'});
      await page.waitForFunction(()=>window.Phaser?.Display?.Canvas?.CanvasPool?.pool?.some(x=>
        [x.parent,x.parent?.game].some(g=>g?.scene?.getScenes?.(true).some(s=>s.listService || s.scene.key==='BattleScene'))));
      const game = await page.evaluateHandle(()=>Phaser.Display.Canvas.CanvasPool.pool
        .flatMap(x=>[x.parent,x.parent?.game]).find(x=>x?.scene?.keys));
      await page.waitForTimeout(1200);
      await game.evaluate(g=>{
        if(g.scene.isActive('BattleScene')){
          g.scene.stop('BattleScene');
          g.scene.start('CreatureLoadScene',{creatureIndex:0});
        }
      });
      await page.waitForFunction(g=>g.scene.getScenes(true).some(s=>s.listService&&s.canvas),game);
      await page.waitForTimeout(1400);
      const response = page.waitForResponse(r=>new URL(r.url()).pathname==='/api/manual/'+step.hero+'/get');
      await game.evaluate((g,id)=>{
        const s=g.scene.getScenes(true).find(s=>s.listService&&s.canvas);
        s.listService.showManual(s,s.canvas,id,()=>{});
      },step.hero);
      if (!(await response).ok()) throw Error('Help request failed');
      await page.waitForTimeout(3000);
    } else if (step.action === 'click') await page.mouse.click(step.x, step.y);
    else if (step.action === 'wait') await page.waitForTimeout(step.ms);
    else if (step.action === 'reload') await page.reload({waitUntil:'domcontentloaded'});
    return page.screenshot({type:'png'});
  }
  const server = http.createServer(async (req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    // The authenticated preview ingress can expose only this exact read path.
    if (req.method === 'GET' && req.url === '/recording.webm' && recording) {
      res.setHeader('Content-Type', 'video/webm');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      return res.end(recording);
    }
    if (req.method !== 'POST' || req.url !== '/' + run || req.headers.origin ||
        req.headers['content-type'] !== 'application/json') return res.writeHead(403).end();
    if (busy) return res.writeHead(409).end();
    busy = true;
    try {
      let body = '';
      for await (const chunk of req) {
        body += chunk;
        if (body.length > 1024) return res.writeHead(413).end();
      }
      let step;
      try { step = JSON.parse(body); } catch { return res.writeHead(400).end(); }
      if (!valid(step, size) || (!page && step.action !== 'open')) return res.writeHead(400).end();
      const data = await perform(step);
      res.setHeader('Content-Type', step.action === 'finish' ? 'video/webm' : 'image/png');
      res.end(data);
    } catch {
      await close().catch(() => {});
      res.writeHead(502).end();
    } finally { busy = false; }
  });
  server.requestTimeout = 10000;
  server.listen(9180, host);
  async function stop() {
    server.close();
    await close().catch(() => {});
    await browser?.close();
  }
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
}

if (require.main === module) start(process.env.AOF_PREVIEW_RUN || process.env.POD_UID?.replaceAll('-', ''), process.env.AOF_BROWSER_BIND);
module.exports = {valid};
