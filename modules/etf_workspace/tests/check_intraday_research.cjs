const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('modules/etf_workspace/static/app.js','utf8');
const elements={};const element=id=>elements[id]??={children:[],replaceChildren(){this.children=[]},append(...items){this.children.push(...items)}};
const cache=new Map();
const context=vm.createContext({$:element,node:(tag,text)=>({tag,text,children:[],append(...items){this.children.push(...items)}}),analysisCache:cache,URL,fmt:String,shortTime:String});
const portfolioStart=source.indexOf("function isPortfolioPlan(");
vm.runInContext(source.slice(portfolioStart,source.indexOf("\n",portfolioStart)),context);
vm.runInContext(source.slice(source.indexOf('function researchKey('),source.indexOf('\nconst pct='))+source.slice(source.indexOf('function renderResearch('),source.indexOf('function renderDecision(')),context);
const data={plan_id:'plan-a',plan:{plan_date:'2026-11-12',analysis_id:'analysis-a'},plan_revision:1,
 selected_analysis:{technical:'technical',news:'news',fundamental:'structure',rationale:'reason',evidence_ids:['N1','N2']}};
cache.set(context.researchKey(data),{news:{market:{items:[{id:'N1',title:'evidence',at:'2026-11-12',url:'https://example.com/evidence'},{id:'N2',title:'bad',at:'2026-11-12',url:'javascript:alert(1)'}]}}});
for(let i=0;i<3;i++){
 context.renderResearch(data);
 const links=element('research-sources').children.filter(n=>n.tag==='a');
 assert.equal(links.length,1,'citations survive each render without duplication');
 assert.equal(links[0].href,'https://example.com/evidence');
 assert.equal(links[0].rel,'noopener noreferrer');
}
context.renderResearch({...data,plan_revision:2});
assert.equal(element('research-sources').children.length,0,'a revised plan cannot show old evidence');
context.renderResearch({...data,plan_id:'plan-b'});
assert.equal(element('research-sources').children.length,0,'switching plans cannot leak prior evidence');
const weekly={background:'demand',as_of:'2026-11-06',source_cutoff:'2026-11-12',cross_source_verified:true,features:{relative_volume:1.2},completed_bars:[{open:3.6,high:3.8,low:3.5,close:3.7,candle:{body:.1,upper_shadow:.1,lower_shadow:.1}}],current_week:{date:'2026-11-12',sessions:4}};
context.renderResearch({...data,selected_analysis:{...data.selected_analysis,wyckoff_analysis:{weekly_direction:'周线偏强',background:'日线回测',price_volume:'量价证据',test:'等待测试',follow_through:'等待跟随',invalidation:'结构失效'},wyckoff_evidence:{weekly}}});
const content=JSON.stringify(element('research-content').children);
assert.ok(content.includes('周线方向'));assert.ok(content.includes('本周未完成'));assert.ok(content.includes('末根完整周K'));
console.log('Research checks passed: citations persist, do not duplicate, and are isolated by plan revision.');

context.renderResearch({...data,selected_analysis:{...data.selected_analysis,enabled:false,execution_status:{entry_enabled:false,planned_quantity:0,disabled_reasons:['净收益风险比未达到1.2'],candidate_constraints:{limits:{minimum_reward_risk:'1.2'},evaluated_lots:[{quantity:100,reward_risk:'0.588235',checks:{cash:true,risk:true,net_reward:true}}]}},chosen_candidate:{label:'拒绝候选',cap:0,risk:{stress_loss:'0'}},rationale_source:'computed_constraints'}});
const corrected=JSON.stringify(element('research-content').children);
assert.ok(corrected.includes('最终执行状态'));assert.ok(corrected.includes('禁止新增T仓'));assert.ok(corrected.includes('现金通过'));assert.ok(corrected.includes('压力损失通过'));assert.ok(corrected.includes('0.588235'));assert.ok(corrected.includes('程序核验理由'));
assert.ok(JSON.stringify(element('research-sources').children).includes('未批准交易份额'));
console.log('Execution explanation checks passed: final permission, concrete constraints, and rejected candidate rendering.');

context.renderResearch({...data,selected_analysis:{...data.selected_analysis,risk_policy:{model_confidence:'low',tags:[{label:'周线与日线分歧',action:'live_confirmation'},{label:'溢价不确定性',action:'observation_only'}]}}});
const riskContent=JSON.stringify(element('research-content').children);
assert.ok(riskContent.includes('作为风险提示'));assert.ok(riskContent.includes('盘中逐项确认'));assert.ok(riskContent.includes('不能声称已消除'));
console.log('Risk policy UI checks passed: advisory confidence and unresolved observations.');

context.renderResearch({...data,plan:{...data.plan,intraday_replan:{basis_price:'3.710',cutoff:'2026-11-13T11:20:00+08:00',published_at:'2026-11-13T11:21:00+08:00'}},selected_analysis:data.selected_analysis});
assert.ok(JSON.stringify(element('research-content').children).includes('跳空后日内重规划'));
console.log('Intraday replan UI check passed: explicit new basis and publication time.');
