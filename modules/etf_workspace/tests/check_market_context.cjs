const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('modules/etf_workspace/static/app.js','utf8'),elements={};
const get=id=>elements[id]??={textContent:'',hidden:false};
const context=vm.createContext({$:get,fmt:(x,n=2)=>Number(x).toFixed(n),clock:x=>x,shortTime:x=>x});
const portfolioStart=source.indexOf("function isPortfolioPlan(");
vm.runInContext(source.slice(portfolioStart,source.indexOf("\n",portfolioStart)),context);
vm.runInContext(source.slice(source.indexOf('function renderPremium('),source.indexOf('function renderReferences(')),context);
const data={plan:{premium_observation_enabled:true,background_factors:{sox:{observation:{symbol:'SOXX',at:'2026-11-12T05:00:00+08:00',return_1d:.02}}}},
 market:{feeds:{etf:{valuation:{premium_fraction:.05,reference_value:1,quote_at:'2026-11-12T13:00:00+08:00'}}}},report:{}};
context.renderPremium(data);
assert.equal(get('premium-panel').hidden,false);
assert.ok(get('premium-summary').textContent.includes('单源参考'));
assert.ok(get('sox-summary').textContent.includes('SOXX代理（不是SOX指数）'));
assert.ok(get('premium-change').textContent.includes('低溢价不等于必涨'));
context.renderPremium({plan:{},market:{feeds:{}},report:{}});
assert.equal(get('premium-panel').hidden,true);
console.log('Context UI checks passed: reference quality, proxy labels, no automatic premium-buy claim.');
