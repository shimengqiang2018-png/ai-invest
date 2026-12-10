const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('modules/etf_workspace/static/app.js','utf8');
const context=vm.createContext({});vm.runInContext(source.slice(source.indexOf('function chartMinute('),source.indexOf('function renderChart(')),context);
const at=time=>'2026-11-11T'+time+':00+08:00';
const feeds={etf:{bars:[{at:at('09:35'),close:3.6},{at:at('15:00'),close:3.7}]},hynix:{bars:[{at:at('09:35'),close:100},{at:at('14:20'),close:101}],chart_points:[{at:at('09:35'),price:100,session:'regular'},{at:at('14:20'),price:101,session:'regular'},{at:at('14:30'),price:102,session:'closing_auction'},{at:at('15:00'),price:103,session:'after_hours'}]}};
const result=context.comparisonSeries(feeds,'2026-11-11');const korean=result.find(s=>s.key==='hynix');
assert.equal(korean.values.at(-1).at,at('15:00'));assert.equal(korean.values.at(-1).session,'after_hours');assert.equal(korean.baseline_at,at('09:35'));assert.equal(korean.values[0].value,0);
assert.equal(feeds.hynix.bars.length,2);assert.equal(feeds.hynix.bars.at(-1).at,at('14:20'));
const path=context.chartPath(korean.values,x=>context.chartMinute(x),y=>y);assert.equal((path.match(/M/g)||[]).length,4);
delete feeds.hynix.chart_points;const missing=context.comparisonSeries(feeds,'2026-11-11').find(s=>s.key==='hynix');assert.equal(missing.values.at(-1).at,at('14:20'));
assert.equal(context.chartMinute(at('15:00')),900);
assert.equal(context.chartTradingMinute(at('11:30')),context.chartTradingMinute(at('13:00')));
assert.equal(context.chartTradingMinute(at('13:05'))-context.chartTradingMinute(at('11:30')),5);
assert.equal(context.chartTradingMinute(at('15:00'))-context.chartTradingMinute(at('09:30')),240);
const lunch=['11:25','11:30','13:00','13:05','13:10','13:25'].map((time,i)=>({at:at(time),value:i}));
const joined=context.chartPath(lunch,x=>context.chartTradingMinute(x),y=>y);
assert.equal((joined.match(/M/g)||[]).length,2); // Only the abnormal 13:10→13:25 gap breaks.
assert.equal((context.chartPath([lunch[1],lunch[3]],()=>0,()=>0).match(/M/g)||[]).length,1);
assert.equal((context.chartPath([lunch[0],lunch[3]],()=>0,()=>0).match(/M/g)||[]).length,2);
assert.equal((context.chartPath([lunch[1],{at:'2026-11-12T13:00:00+08:00',value:1}],()=>0,()=>0).match(/M/g)||[]).length,2);
const foreign={hynix:{chart_points:['11:30','12:00','13:05'].map((time,i)=>({at:at(time),price:100+i,session:'regular'}))}};
assert.equal(context.comparisonSeries(foreign,'2026-11-11')[0].values.length,2);
assert.equal(foreign.hynix.chart_points.length,3); // Display filtering never changes source data.
console.log('Chart checks passed: lunch compressed and joined, abnormal gaps disconnected, original quotes preserved.');

const colors=context.chartColors(["banks","etf","securities","technology"]);assert.equal(new Set(Object.values(colors)).size,4);assert.equal(colors.banks,context.chartColors(["etf","technology","securities","banks"]).banks);
