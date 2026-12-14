const config = require('/app/front/vue.config.js');
config.parallel = false;
config.devServer.host = '127.0.0.1';
config.devServer.proxy['/api'].target = 'http://127.0.0.1:8888';
config.devServer.proxy['/stomp'].target = 'ws://127.0.0.1:8888';
module.exports = config;
