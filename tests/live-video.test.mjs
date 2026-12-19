import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
const source=html.split('// BEGIN_LIVE_VIDEO_PLAYER')[1].split('// END_LIVE_VIDEO_PLAYER')[0];
function fixture(settings={}){
  const nodes=new Map();
  for(const id of ['main-video','video-watch-link','video-status','btn-v1','btn-farm','farm-label','farm-streams','farm-info','btn-custom-video'])nodes.set(id,{parentElement:{},replaceChildren(){},src:'',href:'',textContent:'',classList:{add(){},remove(){}}});
  const timers=[],scripts=[];
  const context=vm.createContext({widgetSettings:settings,Option:class{},Date,URL,URLSearchParams,location:{origin:'https://harutaka114514-eng.github.io'},window:{},setTimeout:fn=>(timers.push(fn),timers.length),clearTimeout(){},loadWidgetFeedData:async()=>({}),document:{getElementById:id=>nodes.get(id),querySelectorAll:()=>[],createElement:()=>({}),head:{append:script=>scripts.push(script)}}});
  vm.runInContext(source,context);
  return {context,nodes,timers,scripts,run:code=>vm.runInContext(code,context)};
}
test('Farm replaces saved STV and follows new streams',()=>{
  const f=fixture({videos:{'btn-stv':'3xfwDdlulDY'}});
  f.run("switchVideo('', 'btn-farm')");
  assert.match(f.nodes.get('video-watch-link').href,/resortfarm\/streams/);
  f.run("updateLiveVideoSources({'btn-farm':{status:'ok',streams:[{id:'NEW12345678',live:true}]}})");
  assert.equal(f.nodes.get('main-video').src,'');
  assert.equal(f.nodes.get('main-video').parentElement.hidden,true);
  assert.equal(f.nodes.get('video-watch-link').href,'https://www.youtube.com/watch?v=NEW12345678');
  f.run("updateLiveVideoSources({'btn-farm':{status:'ok',streams:[{id:'ARC12345678',live:false}]}})");
  assert.equal(f.nodes.get('video-watch-link').href,'https://www.youtube.com/watch?v=ARC12345678');
  assert.equal(f.scripts.length,0);
  f.run("switchVideo('', 'btn-v1')");
  assert.equal(f.nodes.get('main-video').parentElement.hidden,false);
  assert.match(f.nodes.get('farm-label').textContent,/アーカイブ/);
});
test('Video embeds set origin, preserve direct viewing, and explain a blocked player',()=>{
  const f=fixture();f.run("switchVideo('', 'btn-v1')");
  assert.equal(new URL(f.nodes.get('main-video').src).searchParams.get('origin'),'https://harutaka114514-eng.github.io');
  assert.equal(f.nodes.get('video-watch-link').href,'https://www.youtube.com/watch?v=tvgbZZYS4Nk');
  assert.equal(f.scripts[0].src,'https://www.youtube.com/iframe_api');
  f.timers[0]();assert.match(f.nodes.get('video-status').textContent,/YouTubeで開いて/);
  assert.match(html,/allow="autoplay; encrypted-media; picture-in-picture; fullscreen"/);
});
test('Player errors are visible; a successful playback clears the error',()=>{
  const f=fixture();let events;
  f.context.window.YT={Player:class{constructor(id,options){events=options.events;}mute(){}loadVideoById(){}}};
  f.run("switchVideo('', 'btn-v1')");
  events.onError({data:100});assert.match(f.nodes.get('video-status').textContent,/この動画は再生できません/);
  events.onStateChange({data:1});assert.equal(f.nodes.get('video-status').textContent,'');
  events.onAutoplayBlocked();assert.match(f.nodes.get('video-status').textContent,/再生ボタン/);
});
test('Murash tab does not display an unrelated RSS loading status',()=>{
  const status={textContent:'取得中…'};
  const fn=html.slice(html.indexOf('function renderNewsStatus('),html.indexOf('function isDomingoFeed('));
  vm.runInNewContext(fn+"renderNewsStatus('murash');",{document:{getElementById:()=>status}});
  assert.equal(status.textContent,'');
});
