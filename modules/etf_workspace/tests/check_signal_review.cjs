const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('modules/etf_workspace/static/app.js','utf8'),elements={};
function element(tag,text,attrs={}){return {tag,text,attrs,children:[],replaceChildren(){this.children=[]},append(...items){this.children.push(...items)}};}
const get=id=>elements[id]??=element('div');
const context=vm.createContext({$:get,node:element,svg:(tag,attrs,text)=>element(tag,text,attrs),fmt:String,clock:String,pct:String,shortTime:String,labels:{BUY_T:'buy'},chartMinute:at=>new Date(at).getUTCHours()*60+new Date(at).getUTCMinutes()+480,chartPath:()=>''});
vm.runInContext(source.slice(source.indexOf('function chartMinute('),source.indexOf('function renderChart(')),context);
vm.runInContext(source.slice(source.indexOf('function renderReview('),source.indexOf('function addHoldingRow(')),context);
const at='2026-11-12T10:00:00+08:00';
const alignment={conclusion:'calculated-A',summary:{signal_count:1,signal_classifications:{near_retrospective_turn:1},unmatched_turn_count:1},
 signals:[{id:'sig-a',kind:'BUY_T',action:'buy',at,quote_at:at,price:3.7,price_chart_consistent:true,original_rule_reproduced:true,classification:'near_retrospective_turn',rule_version:'test',causes:[],latency_evidence:{quote_age_seconds:0,closed_bar_age_seconds:0,trigger_to_notification_seconds:0}}],
 retrospective_turns:[{id:'turn-a',at,price:3.7,action:'buy',confirmed_after:at}],unmatched_turns:[{at,price:3.7,action:'sell',best_observed_sample:{at,blockers:[{reason:'A-only blocker'}]}}],
 improvements:[{priority:'P2',action:'A-only improvement',unmatched_turn_count:1}],policy:{note:'hindsight only'}};
const stats={net:'0',completed_rounds:0,win_rate:null,trades:[]};
const assetA={plan_id:'a',name:'asset-A',symbol:'sh513310',samples:1,data_complete:false,bars:[{at,close:3.7,low:3.69,high:3.71}],signal_alignment:alignment,actual:stats,simulated:stats};
const assetB={...assetA,plan_id:'b',name:'asset-B',symbol:'sh512880',signal_alignment:{...alignment,conclusion:'calculated-B',signals:[],retrospective_turns:[],unmatched_turns:[],improvements:[],summary:{signal_count:0,signal_classifications:{},unmatched_turn_count:0}}};
const review={status:'complete',assets:[assetA,assetB],model_review:{summary:'global must not replace per-asset summary',assets:[{symbol:'sh513310',summary:'A-summary',findings:['A-finding'],improvements:[]},{symbol:'sh512880',summary:'B-summary',findings:['B-finding'],improvements:[]}]}};
const allText=n=>[n.text||'',n.textContent||'',...n.children.map(allText)].join(' ');
context.renderReview(review,'a');
assert.equal(get('review-summary').textContent,'calculated-A');
assert(get('review-chart').children.some(n=>n.attrs['data-review-signal']==='sig-a'));
assert(get('review-chart').children.some(n=>n.attrs['data-review-turn']==='turn-a'));
assert(allText(get('review-alignment-rows')).includes('A-only blocker'));
context.renderReview(review,'b');
assert.equal(get('review-summary').textContent,'calculated-B');
assert(!get('review-chart').children.some(n=>n.attrs['data-review-signal']||n.attrs['data-review-turn']));
assert(!allText(get('review-alignment-rows')).includes('A-only blocker'));
assert(!allText(get('review-actions')).includes('A-only improvement'));
assert(!allText(get('review-detail')).includes('A-finding'));
context.renderSignalAlignment(undefined);assert(get('review-alignment').hidden);
console.log('Signal review checks passed: markers, per-asset conclusions/blockers, switching isolation and missing review.');
