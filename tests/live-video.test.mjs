import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
const source=html.split('// BEGIN_LIVE_VIDEO_PLAYER')[1].split('// END_LIVE_VIDEO_PLAYER')[0];
function fixture(settings={}){
  const nodes=new Map();
  for(const id of ['main-video','video-watch-link','video-status','btn-v1','btn-local','local-title','local-next','local-info','btn-custom-video'])nodes.set(id,{parentElement:{},replaceChildren(){},src:'',href:'',textContent:'',classList:{add(){},remove(){}}});
  const timers=[],scripts=[];
  const context=vm.createContext({widgetSettings:settings,Option:class{},Date,URL,URLSearchParams,location:{origin:'https://harutaka114514-eng.github.io'},window:{},setTimeout:fn=>(timers.push(fn),timers.length),clearTimeout(){},loadWidgetFeedData:async()=>({}),document:{getElementById:id=>nodes.get(id),querySelectorAll:()=>[],createElement:()=>({}),head:{append:script=>scripts.push(script)}}});
  vm.runInContext(source,context);
  return {context,nodes,timers,scripts,run:code=>vm.runInContext(code,context)};
}
test('Local videos stay stable, skip expired and blocked embeds, and stop after exhausting options',()=>{
  const f=fixture();let events;
  f.context.window.YT={Player:class{constructor(id,options){events=options.events;}mute(){}loadVideoById(id){this.id=id;}}};
  const input="updateLiveVideoSources({'btn-local':{items:['AAA12345678','BBB12345678','OLD12345678'].map((id,i)=>({id,title:id,expiresAt:Date.now()+(i===2?-1:90000)}))}})";
  f.run(input);
  f.run("switchVideo('', 'btn-local')");
  const first=f.run('currentVideoId');
  assert.match(first,/^(AAA|BBB)/);
  assert.match(f.nodes.get('main-video').src,new RegExp('/embed/'+first));
  f.run(input);
  assert.equal(f.run('currentVideoId'),first);
  events.onError({data:150});
  assert.notEqual(f.run('currentVideoId'),first);
  assert.match(f.run('youtubePlayer.id'),/^(AAA|BBB)/);
  events.onError({data:101});
  assert.equal(f.nodes.get('main-video').parentElement.hidden,true);
  f.run("switchVideo('', 'btn-v1')");
  assert.equal(f.nodes.get('main-video').parentElement.hidden,false);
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
test('Local pick changes at Japan midnight and stays fixed on reload',()=>{
  const saved=new Map();
  const data="updateLiveVideoSources({'btn-local':{items:['AAA12345678','BBB12345678'].map(id=>({id,title:id,expiresAt:Date.now()+90000}))}})";
  function pick(instant){
    const f=fixture();
    f.context.localStorage={getItem:k=>saved.get(k),setItem:(k,v)=>saved.set(k,v)};
    f.context.Date=class extends Date {static now(){return Date.parse(instant);}};
    f.run(data);
    return f.run("liveVideoSources['btn-local']");
  }
  const first=pick('2026-12-19T14:59:30Z');
  assert.equal(pick('2026-12-19T14:59:59Z'),first);
  assert.notEqual(pick('2026-12-19T15:00:00Z'),first);
});

test('Replace a saved council video and cycle through unseen local clips',()=>{
  const f=fixture();
  f.context.localStorage={getItem:()=>new Date(Date.now()+9*3600000).toISOString().slice(0,10)+'AAA12345678',setItem(){}};
  f.run("updateLiveVideoSources({'btn-local':{items:['平取町議 会定例会','二風谷','鵡川','静内'].map((title,i)=>({title,id:'ABCDEF'[i].repeat(3)+'12345678',expiresAt:Date.now()+90000}))}})");
  f.run("switchVideo('', 'btn-local')");
  const picks=new Set([f.run('currentVideoId'),f.run('nextLocal();currentVideoId'),f.run('nextLocal();currentVideoId')]);
  assert.equal(picks.size,3);
  assert.ok(!picks.has('AAA12345678'));
});
