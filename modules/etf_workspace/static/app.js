"use strict";
const $ = id => document.getElementById(id);
let csrf = "", snapshot = null, chartMode = "price", activeTab = "signals", requestId = "", refreshing = false;
let selectedPlanId = "", filterDate = "", fillPlanId = "", fillPlanRevision = null, fillPurpose = "";
const labels = {PORTFOLIO_BUY:"核心调仓买入",PORTFOLIO_SELL:"核心调仓卖出",BUY_T:"正T买点",SELL_T:"反T卖点",LONG_STOP:"新增仓止损",LONG_TIME_EXIT:"尾盘退出",LONG_TAKE_PROFIT:"新增仓止盈",LONG_EARLY_EXIT:"提前退出",SHORT_FAILURE:"反T失效",SHORT_TIME_EXIT:"反T回补",SHORT_BUYBACK:"反T回补",REDUCTION_REVIEW:"减仓待确认",REFERENCE_UNAVAILABLE:"参照不可用",DATA_UNAVAILABLE:"行情不可用",PLAN_INVALIDATED:"计划失效",BREAKOUT_HOLD:"突破观察",UNRESOLVED_POSITION:"持仓待核对"};
const statuses = {replan_waiting_confirmation:"新计划等待发布后闭合线",older_position_open:"其他日期T仓待处理",closed:"市场休市",watching:"等待买卖点",tracking_fill:"跟踪已登记T仓",plan_not_active:"计划未生效",daily_round_complete:"当日一轮已完成",outside_entry_window:"非入场时段",reference_unavailable:"参照行情待确认",reference_warmup:"等待交易时段闭合K线",gap_invalidated:"跳空使计划失效",etf_bars_unavailable:"等待闭合K线",etf_bars_unaligned:"等待数据对齐",unavailable:"行情暂不可用",waiting_for_monitor:"等待监控同步",analysis_observe:"盘前建议观望",portfolio_blocked:"组合风控暂停入场",entry_direction_blocked:"盘前方向拦截候选",entry_quality_rejected:"入场质量校验未通过"};
let refNames = {chinext:["创业板指","399006",60],hynix:["SK 海力士","000660.KS",20],samsung:["三星电子","005930.KS",20]};
const fmt = (v,n=3) => v===null||v===undefined||!Number.isFinite(Number(v)) ? "—" : Number(v).toFixed(n);
const clock = value => value ? new Date(value).toLocaleTimeString("zh-CN",{hour12:false,timeZone:"Asia/Shanghai"}) : "—";
const shortTime = value => value ? new Date(value).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false,timeZone:"Asia/Shanghai"}) : "—";
function node(tag,text,cls){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;}
function toast(text){$("toast").textContent=text;$("toast").hidden=false;setTimeout(()=>$("toast").hidden=true,4000);}
async function api(path,body){const res=await fetch(path,{method:body?"POST":"GET",headers:body?{"Content-Type":"application/json","X-CSRF-Token":csrf}:{},body:body?JSON.stringify(body):undefined,cache:"no-store",signal:AbortSignal.timeout(12000)});let data;try{data=await res.json();}catch{throw new Error("服务器响应异常，请稍后重试");}if(!res.ok){if(res.status===401)showLogin();throw new Error(data.error||"请求失败");}return data;}
function showLogin(){csrf="";window.location.assign("/");}
function showApp(){$("app").hidden=false;}
function isPortfolioPlan(plan){return ["portfolio-equal20-weekly-v1","portfolio-us-reference-fixed60-v1"].includes(plan?.portfolio_policy);}
function isFixed60(plan){return plan?.portfolio_policy==="portfolio-us-reference-fixed60-v1";}
function portfolioName(plan){return plan?.strategy_name||(isFixed60(plan)?"海外参考动量＋固定60%仓位":"四ETF等权周再平衡");}
function portfolioSchedule(plan){return isFixed60(plan)?"每日盘前评估，调仓时先卖后买，只使用已确认现金。":"每周首个共同交易日卖出，下一共同交易日买入。";}
function portfolioAllocation(data){const allocation={...(data.plan?.allocation||{}),...(data.report?.allocation||{})};if(data.report?.status==="portfolio_blocked")allocation.blocked_reasons=[...(allocation.blocked_reasons||[]),...(data.report.reasons||[]).map(r=>typeof r==="string"?r:r.label||r.reason||"等待核验")];return allocation;}
function portfolioEvent(data){
 const action=portfolioAllocation(data).action;
 const kind=action==="buy"?"PORTFOLIO_BUY":action==="sell"?"PORTFOLIO_SELL":"";
 return (data.report?.events||[]).find(event=>event.kind===kind);
}
function portfolioRemaining(allocation){return allocation.remaining_quantity??allocation.forecast_remaining_quantity??allocation.planned_quantity??0;}
function portfolioBlocked(allocation){return (allocation.blocked_reasons||[]).map(reason=>typeof reason==="string"?reason:reason.message||reason.reason||reason.code||"等待核验");}
function portfolioAction(allocation){return ({buy:"今日买入",sell:"今日卖出",hold:"今日持有"})[allocation.action]||"等待计划核验";}
function configurePortfolioView(data){
 const core=isPortfolioPlan(data.plan),position=data.state?.position;
 $("score-panel").hidden=core;$("references-panel").hidden=core;
 $("chart-compare").hidden=core;$("t-plan-levels").hidden=core&&!position;
 $("portfolio-plan-levels").hidden=!core;$("allocation-reason").hidden=!core;
 $("position-panel-title").textContent="已登记T仓";
 $("position-entry-label").textContent="本轮成交价";$("position-net-label").textContent="已完成T净额";
 $("execution-note").textContent=core?portfolioSchedule(data.plan)+"实际成交后逐笔登记。":"成交后手动登记，系统才会跟踪该笔T仓的退出条件。";
 if(core&&chartMode!=="price")setChart("price");
}
function renderPortfolioSummary(data){
 if(!isPortfolioPlan(data.plan))return;
 const allocation=portfolioAllocation(data),event=portfolioEvent(data),blocked=portfolioBlocked(allocation);
 const remaining=portfolioRemaining(allocation),today=data.now.slice(0,10),position=data.state?.position;
 $("allocation-action").textContent=portfolioAction(allocation);
 $("allocation-weight").textContent=`${fmt(Number(allocation.target_weight??.2)*100,0)}%`;
 $("allocation-budget").textContent=`¥${fmt(allocation.cash_budget,2)}`;
 $("allocation-quantity").textContent=`${Number(remaining).toLocaleString()}份`;
 $("allocation-reference").textContent=fmt(allocation.reference_close);
 $("allocation-cutoff").textContent=allocation.price_cutoff||"等待核验";
 const progress=`已登记 ${allocation.completed_quantity??0}份`+(allocation.action==="buy"?` · 剩余预算 ¥${fmt(allocation.remaining_cash_budget??allocation.cash_budget,2)} · 已用含佣金 ¥${fmt(allocation.spent_cash??0,2)}`:"");
 $("allocation-reason").textContent=[allocation.reason||allocation.rationale,progress,...blocked].filter(Boolean).join("。 ");
 $("signal-quantity").textContent=`${portfolioAction(allocation)} · 剩余 ${remaining}份`;
 if(position){$("execution-note").textContent="已有登记T仓继续按原退出条件处理。"+portfolioSchedule(data.plan);return;}
 $("position-panel-title").textContent="实际核心持仓";$("position-tag").textContent=`目标${fmt(Number(allocation.target_weight)*100,0)}%`;
 const holding=(data.account?.holdings||[]).find(item=>item.symbol===data.plan.symbol);
 $("position-quantity").textContent=Number(holding?.quantity??0).toLocaleString();
 $("position-entry-label").textContent="计划参考价";$("position-entry").textContent=fmt(allocation.reference_close);
 $("position-net-label").textContent="当日调仓佣金";
 const fills=(data.history||[]).filter(item=>item.purpose==="portfolio_rebalance"&&item.at?.slice(0,10)===today);
 const fees=fills.reduce((sum,item)=>sum+Number(item.fee||0),0);
 $("net").textContent=`¥${fmt(fees,2)}`;$("net").className="";
 $("round-status").textContent="核心成交（无T利润）";$("keep-reduction").hidden=true;
 const age=data.report.at?(new Date(data.now)-new Date(data.report.at))/1000:Infinity;
 if(!data.plan_active)return;
 if(!data.market_open){$("notice").textContent=`当前休市。${portfolioName(data.plan)}按当日计划同步成交记录。`;}
 else if(age>120){$("notice").textContent="监控状态超过120秒未更新，核心调仓信号等待核验。";}
 else{$("notice").textContent=blocked.length?blocked.join("。 "):`${portfolioName(data.plan)}监控中。实际分批成交登记后更新剩余计划与账户。`;}
 $("notice").className="notice"+(age>120&&data.market_open||blocked.length?" warning":"");
 $("signal-title").textContent=age>120&&data.market_open?"监控待检查":blocked.length?"核心调仓待确认":event?(labels[event.kind]||event.kind):allocation.action==="hold"?"今日持有":`${portfolioAction(allocation)} · 等待实时信号`;
 $("signal-symbol").textContent=event?.kind==="PORTFOLIO_BUY"?"↗":event?.kind==="PORTFOLIO_SELL"?"↘":"·";
 $("signal-description").textContent=blocked.length?blocked.join("。 "):event?.message||allocation.reason||allocation.rationale||"按冻结目标与独立资金预算核对核心仓位。";
}
function renderPortfolioResearch(data){
 const root=$("research-content"),allocation=portfolioAllocation(data),analysis=data.selected_analysis;
 const strategy=node("article");strategy.append(node("h3",portfolioName(data.plan)),node("p",(isFixed60(data.plan)?"风险ETF择一，目标60%。国债条件满足时总仓位最高95%。":"四只ETF等权配置，各标的买入预算独立冻结。")+portfolioSchedule(data.plan)));root.append(strategy);
 const execution=node("article");execution.append(node("h3",portfolioAction(allocation)),node("p",allocation.reason||allocation.rationale||"依据已核对持仓、账户净值与前收盘价确定调仓数量。"),node("p",`目标 ${fmt(Number(allocation.target_weight??.2)*100,0)}% · 价格截至 ${allocation.price_cutoff||"等待核验"} · 前收盘 ${fmt(allocation.reference_close)} · 剩余 ${portfolioRemaining(allocation)}份`));
 for(const reason of portfolioBlocked(allocation))execution.append(node("p",reason));root.append(execution);
 if(analysis?.news){const item=node("article");item.append(node("h3","消息与执行风险"),node("p",analysis.news));root.append(item);}
 if(data.state?.position)root.append(node("p","已有T仓继续跟踪原退出条件，实际退出成交仍登记到T仓账本。","small muted"));
 renderNewsSources(data,analysisCache.get(researchKey(data)));
}
function renderPortfolioDecision(data){
 const allocation=portfolioAllocation(data),root=$("decision-reasons");root.replaceChildren();
 $("decision-at").textContent=`本轮 ${clock(data.report.at)}`;
 root.append(node("span",`${portfolioName(data.plan)} · ${portfolioAction(allocation)} · 目标${fmt(Number(allocation.target_weight)*100,0)}%`,"condition"));
 root.append(node("span",`冻结预算 ¥${fmt(allocation.cash_budget,2)} · 剩余 ${portfolioRemaining(allocation)}份 · 价格截至 ${allocation.price_cutoff||"等待核验"}`,"condition"));
 for(const reason of portfolioBlocked(allocation))root.append(node("span",reason,"condition pending"));
 for(const event of data.report.events||[])root.append(node("span",event.message||labels[event.kind]||event.kind,"condition"));
 if(data.report.position_evidence)root.append(node("span",data.report.position_evidence.reason,"condition"));
 if(data.report.allocation)for(const reason of data.report.reasons||[])root.append(node("span",typeof reason==="string"?reason:`${reason.passed?"✓":"·"} ${reason.label||reason.reason}`,"condition "+(reason.passed?"passed":"pending")));
 const observation=data.report.intraday_observer;
 if(observation){root.append(node("span",`日内T研究观察 · ${observation.status} · 已观察候选 ${observation.unique_candidates_observed??0}条`,"condition"));for(const c of observation.candidates||[])root.append(node("span",`${c.side==="long"?"正T":"反T"}研究候选 · ${clock(c.confirmed_at)} · 预算数量${c.quantity} · 估计扣费目标¥${fmt(c.estimated_target_net,2)}`,"condition pending"));for(const reason of observation.rejections||[])root.append(node("span",`T观察校验 ${reason}`,"condition pending"));if(observation.paper)root.append(node("span",`纸面回转 ${observation.paper.completed_rounds}轮 · 纸面净额¥${fmt(observation.paper.net,2)} · 未结束${observation.paper.unresolved_count}笔`,"condition"));}
 const risk=data.report.portfolio_risk;
 const marks=Object.entries(risk?.indicative_marks||{}).map(([symbol,mark])=>
  `${symbol.slice(2)} ${mark.resume_at?`停牌至 ${mark.resume_at}，前收盘价`:"盘口待核对，最近报价"} ${fmt(mark.price)}`);
 $("decision-risk").textContent=risk?.status==="indicative"
  ?`组合估算权益 ¥${fmt(risk.nav,2)} · ${marks.join("；")}`
  : risk?.status==="unavailable" ? `组合权益待核对${risk.missing_symbols?.length?" · 缺少 "+risk.missing_symbols.map(s=>s.slice(2)).join("、"):""}${marks.length?" · "+marks.join("；"):""}`
  : risk?.status==="ready" ? `组合实时权益 ¥${fmt(risk.nav,2)} · 距亏损底线 ¥${fmt(risk.remaining_loss_budget,2)}`
  : allocation.reason||allocation.rationale||"实际成交逐笔更新现金与份额，并保留与计划不一致的成交事实。";
}
$("logout").addEventListener("click",async()=>{try{await api("/api/logout",{});}finally{showLogin();}});
$("refresh").addEventListener("click",()=>refresh());
async function refresh(){if(!csrf||refreshing)return;refreshing=true;try{const requested=selectedPlanId;const received=await api("/api/state"+(requested?"?plan_id="+encodeURIComponent(requested):""));if(requested!==selectedPlanId){setTimeout(refresh,0);return;}snapshot=received;render(snapshot);$("connection").textContent="已连接";$("live-dot").className="dot";}catch(err){$("connection").textContent="连接中断";$("live-dot").className="dot offline";if(!$("app").hidden){$("notice").textContent="连接中断，当前显示上次数据；新的买卖信号尚未确认。";$("notice").className="notice warning";}}finally{refreshing=false;}}
function render(data){if(!renderPlanSelection(data))return;renderAutomation(data);configurePortfolioView(data);renderResearch(data);renderDecision(data);refreshResearch(data);const {plan,report,state,market}=data;refNames=Object.fromEntries(Object.entries(data.plan_references||{}).map(([key,spec])=>[key,[spec.name,spec.symbol,plan.weights?.[key]]]));$("account-name").textContent=data.username||"admin";$("selected-title").textContent=plan.name||plan.symbol;$("asset-name").textContent=plan.name||"ETF";$("asset-code").textContent=plan.symbol.slice(2);$("primary-reference").textContent=(data.plan_references?.[plan.primary_reference||"chinext"]?.name||"主参照")+"主导";$("reference-weights").textContent=Object.values(plan.weights||{}).join(" / ");$("buy-score-threshold").textContent=`买点 ≥ +${plan.score_threshold}`;$("sell-score-threshold").textContent=`反T ≤ −${plan.score_threshold}`;$("fill-quantity").max=plan.max_trade_quantity;const feeds=market.feeds||{},etf=feeds.etf;$("clock").textContent=clock(data.now);$("plan-date").textContent=`计划 ${plan.plan_date}`;$("signal-quantity").textContent=plan.entry_enabled===false?"观望 · 不新增T仓":`每笔 ${plan.planned_quantity??plan.trade_quantity} 份`;
 const today=data.now.slice(0,10), age=report.at?(new Date(data.now)-new Date(report.at))/1000:Infinity;
 let notice=plan.entry_enabled===false&&data.plan_active?"盘前分析建议观望，不产生新增买卖点；已有登记T仓继续跟踪退出。":data.plan_status==="draft"?"当前计划为草稿，不会触发交易信号。复核后发布才会启用监控。":data.plan_status==="archived"?"当前计划已归档，仅供回看历史信号与成交。":!data.plan_active?(today<plan.plan_date?`计划将在 ${plan.plan_date} 生效。当前只显示行情与历史记录。`:`${plan.plan_date} 计划已过期，新增买卖点已暂停；请复盘后更新计划。`):!data.market_open?"当前休市。页面继续同步监控状态，行情显示各自最后报价时间。":age>120?"监控状态超过120秒未更新，请检查服务器服务；当前信号不可用于执行。":"监控运行中。信号使用闭合5分钟K线；真实成交请及时登记。";
 $("notice").textContent=notice;$("notice").className="notice"+(age>120||today>plan.plan_date?" warning":"");
 if(etf){$("etf-price").textContent=fmt(etf.price);const change=etf.previous?(etf.price/etf.previous-1)*100:null;$("etf-change").textContent=change===null?"—":`${change>=0?"+":""}${fmt(change,2)}%`;$("etf-change").className="change "+(change>=0?"up":"down");$("etf-open").textContent=fmt(etf.open);const bars=etf.bars||[];$("etf-high").textContent=bars.length?fmt(Math.max(...bars.map(x=>x.high))):"—";$("etf-low").textContent=bars.length?fmt(Math.min(...bars.map(x=>x.low))):"—";$("quote-time").textContent=`报价 ${clock(etf.quote_at)}`;const fresh=(new Date(data.now)-new Date(etf.quote_at))/1000<=plan.quote_max_age_seconds;$("quote-fresh").textContent=!data.market_open?"休市报价":fresh?"时效通过":"报价过期";}else{for(const id of ["etf-price","etf-change","etf-open","etf-high","etf-low"])$(id).textContent="—";$("etf-change").className="change";$("quote-time").textContent="等待报价";$("quote-fresh").textContent="暂无行情";}
 const current=(report.events||[]).find(e=>!["REFERENCE_UNAVAILABLE"].includes(e.kind));$("signal-title").textContent=!data.plan_active?(data.plan_status==="draft"?"计划草稿":data.plan_status==="archived"?"计划已归档":today<plan.plan_date?"等待计划日期":"计划已过期"):age>120?"监控待检查":current?(labels[current.kind]||current.kind):(statuses[report.status]||"等待信号");$("signal-symbol").textContent=current?.kind.includes("BUY")?"↗":current?.kind.includes("SELL")?"↘":"·";$("signal-description").textContent=current?.message||report.entry_rejection||(!data.market_open?"下一交易时段继续按计划检测。":"价格、联动与形态全部满足后才产生信号。");$("monitor-time").textContent=`监控 ${clock(report.at)}`;
 const score=report.score;$("score").textContent=score===undefined||score===null?"—":`${score>0?"+":""}${score}`;$("score-label").textContent=score==null?"待确认":score>=plan.score_threshold?"偏强":score<=-plan.score_threshold?"偏弱":"分歧";$("score-dot").setAttribute("cx",150+(score||0)*1.5);$("score-dot").setAttribute("fill",score>=plan.score_threshold?"#d45e52":score<=-plan.score_threshold?"#17846b":"#738195");
 const pos=state.position;$("position-quantity").textContent=pos?pos.quantity.toLocaleString():"0";$("position-tag").textContent=pos?(pos.side==="long"?"正T待卖出":"反T待回补"):"无待处理T仓";$("position-entry").textContent=pos?fmt(pos.entry):"—";$("net").textContent=`${Number(data.net)>=0?"+":"−"}¥${fmt(Math.abs(Number(data.net)),2)}`;$("net").className=Number(data.net)>=0?"up":"down";$("round-status").textContent=`当日完成 ${(state.completed||{})[today]||0} / 1 轮`;$("keep-reduction").hidden=pos?.side!=="short";
 $("buy-zone").textContent=(plan.buy_zone||[]).map(x=>fmt(x)).join("—");$("sell-zone").textContent=(plan.sell_zone||[]).map(x=>fmt(x)).join("—");$("stop-price").textContent=fmt(plan.stop_loss);$("reverse-stop").textContent=fmt(plan.reverse_stop);$("quantity-rule").textContent=plan.entry_enabled===false?"观望 · 不新增T仓":`${plan.planned_quantity??plan.trade_quantity}份 / 最多1轮`;
 renderReferences(data);renderPremium(data);renderChart(data);renderRecords(data);$("signal-count").textContent=data.signals.length;$("history-count").textContent=data.history.length;$("market-updated").textContent=`采集 ${clock(market.at)}`;$("chart-date").textContent=`${etf?.bars?.at(-1)?.at?.slice(0,10)||today} · 北京时间`;renderPortfolioSummary(data);
}
function renderPremium(data){
 if(isPortfolioPlan(data.plan)){$("premium-panel").hidden=true;return;}
 const enabled=data.plan.premium_observation_enabled||data.plan.background_factors?.sox;$("premium-panel").hidden=!enabled;if(!enabled)return;
 const v=data.market.feeds?.etf?.valuation,c=data.report.premium_context;
 const age=v&&data.now?(new Date(data.now)-new Date(v.quote_at))/1000:Infinity;const quoteStatus=!data.market_open?"休市参考":age>=-30&&age<=data.plan.quote_max_age_seconds?"报价时效通过":"报价已过期";
 $("premium-summary").textContent=v?`参考溢价 ${v.premium_fraction>=0?"+":""}${fmt(v.premium_fraction*100,2)}% · 参考估值 ${fmt(v.reference_value,4)}元 · ${quoteStatus} ${shortTime(v.quote_at)}。单源参考口径，无估值独立更新时间，不当作已验证的实时IOPV。`:"参考估值不可用，暂不能判断溢价。不会用昨日净值替代盘中IOPV。";
 const change=c?.change_15m,position=({low:"当日低位",high:"当日高位",middle:"当日中段",insufficient_samples:"样本不足"})[c?.relative_position]||"等待盘中采样";
 $("premium-change").textContent=`溢价相对位置：${position}。`+(change?`15分钟溢价变化 ${fmt(change.premium_delta_pp,2)}个百分点，${({expanding:"扩张",contracting:"收缩",flat:"平稳"})[change.state]}；ETF ${fmt(change.price_return*100,2)}%，参考估值 ${fmt(change.reference_return*100,2)}%。观察截至 ${clock(c.snapshot.quote_at)}。`:"积累同口径采样后展示15分钟变化。")+"低溢价不等于必涨，高溢价不等于必跌。";
 const factor=data.plan.background_factors?.sox,o=factor?.observation;
 $("sox-summary").textContent=o?`费半隔夜背景：${o.symbol==='^SOX'?"SOX指数":(o.symbol||"未知")+"代理（不是SOX指数）"}，${shortTime(o.at)}，涨跌 ${o.return_1d!=null?fmt(o.return_1d*100,2)+"%":"未取得可靠前收盘"}。仅作弱正向假设，不加入盘中实时评分。`:"费半隔夜背景数据缺失；弱正向关系尚未验证，不伪造报价或加入盘中实时评分。";
}
function renderReferences(data){const root=$("references");root.replaceChildren();for(const [key,[name,code,weight]]of Object.entries(refNames)){const feed=data.market.feeds[key],dir=data.report.directions?.[key];const item=node("div",undefined,"reference-item"),top=node("div",undefined,"reference-top"),left=node("div"),right=node("div");left.append(node("div",name,"reference-name"),node("div",code,"reference-code"));const change=feed?.previous?(feed.price/feed.previous-1)*100:null;right.append(node("div",feed?Number(feed.price).toLocaleString("en-US",{maximumFractionDigits:data.plan_references?.[key]?.source==="korea"?0:2}):"—","reference-price"),node("div",change===null?"等待行情":`${change>=0?"+":""}${fmt(change,2)}%`,"reference-change "+(change>=0?"up":"down")));top.append(left,right);const bottom=node("div",undefined,"reference-bottom");bottom.append(node("span",`${weight}% · ${data.plan.reference_signs?.[key]===-1?"反向":"同向"}`,"weight"),node("span",`${feed?.source||"—"} · ${clock(feed?.quote_at)}`),node("span",(dir===1?"原始偏强":dir===-1?"原始偏弱":dir===0?"中性":"待确认")+(data.report.reference_contributions?.[key]!=null?` · 贡献 ${data.report.reference_contributions[key]>0?"+":""}${data.report.reference_contributions[key]}`:""),"direction "+(dir===1?"strong":dir===-1?"weak":"")));item.append(top,bottom);root.append(item);}}
const NS="http://www.w3.org/2000/svg";
function svg(tag,attrs,text){const n=document.createElementNS(NS,tag);Object.entries(attrs||{}).forEach(([k,v])=>n.setAttribute(k,v));if(text!==undefined)n.textContent=text;return n;}
function chartMinute(at){const parts=new Intl.DateTimeFormat("en-GB",{timeZone:"Asia/Shanghai",hour12:false,hour:"2-digit",minute:"2-digit"}).formatToParts(new Date(at));return Number(parts.find(p=>p.type==="hour").value)*60+Number(parts.find(p=>p.type==="minute").value);}
function chartTradingOffset(minute){return minute<=690?minute:minute<780?690:minute-90;}
function chartTradingMinute(at){return chartTradingOffset(chartMinute(at));}
function chartSessionPoint(at){const minute=chartMinute(at);return minute>570&&(minute<=690||minute>=780&&minute<=900);}
function chartPath(points,x,y){return points.map((p,i)=>{const previous=points[i-1],gap=previous?new Date(p.at)-new Date(previous.at):0;const lunch=previous&&chartMinute(previous.at)===690&&[780,785].includes(chartMinute(p.at))&&[5400000,5700000].includes(gap);return `${!i||gap>300000&&!lunch?"M":"L"}${x(p.at)},${y(p.value)}`;}).join(" ");}
function comparisonSeries(feeds,day){
 const raw=Object.entries(feeds).map(([key,f])=>({key,points:(f.chart_points?.length?f.chart_points.map(p=>({at:p.at,price:p.price,session:p.session})):(f.bars||[]).map(b=>({at:b.at,price:b.close,session:"regular"}))).filter(p=>p.at.slice(0,10)===day&&chartSessionPoint(p.at)).sort((a,b)=>new Date(a.at)-new Date(b.at))})).filter(s=>s.points.length);
 const common=raw.length?raw[0].points.find(p=>raw.every(s=>s.points.some(v=>v.at===p.at)))?.at:null;
 return raw.map(s=>{const baseline=(common?s.points.find(p=>p.at===common):s.points[0]);return {key:s.key,baseline_at:baseline.at,values:s.points.filter(p=>p.at>=baseline.at).map(p=>({at:p.at,value:(p.price/baseline.price-1)*100,session:p.session}))};});
}
function chartColors(keys){const colors={etf:"#397e6d"},palette=["#bd9161","#6889b4","#9b8791","#b47966","#808a5c","#9284ba","#648c8f"];keys.filter(k=>k!=="etf").sort().forEach((key,i)=>{colors[key]=palette[i%palette.length];});return colors;}
function renderChart(data){const root=$("chart");root.replaceChildren();const legend=$("chart-legend");legend.replaceChildren();const feeds=data.market.feeds, primary=feeds.etf;const regular=b=>{return chartSessionPoint(b.at);};const bars=(primary?.bars||[]).filter(regular);$("chart-empty").hidden=bars.length>0;$("chart-empty").textContent=data.market.loading?"正在读取行情…":"暂无当日完整K线，等待下一次采集。";if(!bars.length)return;
 const left=14,right=875,top=18,bottom=258,volumeBottom=297;let series=[];const colors=chartColors(Object.keys(feeds));
 const day=bars.at(-1).at.slice(0,10);const x=t=>left+(chartTradingMinute(t)-570)/240*(right-left);
 if(chartMode==="compare")series=comparisonSeries(feeds,day);
 let values=chartMode==="price"?bars.flatMap(b=>[b.high,b.low]):series.flatMap(s=>s.values.map(v=>v.value));let min=Math.min(...values),max=Math.max(...values),pad=Math.max((max-min)*.13,chartMode==="price"?.003:.1);min-=pad;max+=pad;const y=v=>bottom-(v-min)/(max-min)*(bottom-top);
 for(let i=0;i<5;i++){const value=min+(max-min)*i/4,yy=y(value);root.append(svg("line",{x1:left,x2:right,y1:yy,y2:yy,stroke:"#edf0f4","stroke-dasharray":"3 5"}),svg("text",{x:right+11,y:yy+3,fill:"#a0aab6","font-size":"10","font-family":"sans-serif"},`${fmt(value,chartMode==="price"?3:2)}${chartMode==="compare"?"%":""}`));}
 const addLegend=(text,color)=>{const item=node("span");const icon=svg("svg",{width:13,height:6,"aria-hidden":"true"});icon.append(svg("line",{x1:0,x2:13,y1:3,y2:3,stroke:color,"stroke-width":2}));item.append(icon,document.createTextNode(text));legend.append(item);};
 if(chartMode==="price"){
  for(const [zone,color] of (isPortfolioPlan(data.plan)?[]:[[data.plan.buy_zone||[],"#17846b"],[data.plan.sell_zone||[],"#d45e52"]])){const hi=Math.min(max,zone[1]),lo=Math.max(min,zone[0]);if(hi>lo)root.append(svg("rect",{x:left,y:y(hi),width:right-left,height:y(lo)-y(hi),fill:color,"fill-opacity":.045}));}
  const maxVolume=Math.max(...bars.map(b=>b.volume),1),w=Math.max(3,Math.min(9,(right-left)/bars.length*.5));
  bars.forEach((b,i)=>{const open=b.open??bars[Math.max(0,i-1)].close,color=b.close>=open?"#d5796b":"#48987c",xx=x(b.at);root.append(svg("line",{x1:xx,x2:xx,y1:y(b.high),y2:y(b.low),stroke:color,"stroke-width":1}),svg("rect",{x:xx-w/2,y:y(Math.max(open,b.close)),width:w,height:Math.max(1,Math.abs(y(open)-y(b.close))),fill:color}),svg("rect",{x:xx-w/2,y:volumeBottom-b.volume/maxVolume*26,width:w,height:b.volume/maxVolume*26,fill:color,"fill-opacity":.45}));});
  const ma=bars.map((b,i)=>({at:b.at,value:i<2?null:(b.close+bars[i-1].close+bars[i-2].close)/3})).filter(b=>b.value!==null);root.append(svg("path",{d:chartPath(ma,x,y),fill:"none",stroke:"#c8a779","stroke-width":1.5}));addLegend(data.plan.symbol.slice(2)+" · 5分钟","#397e6d");addLegend("MA3","#c8a779");if(!isPortfolioPlan(data.plan))addLegend("买区 / 卖区","#a9bdb2");
 }else{for(const s of series){
  const regularPoints=s.values.filter(p=>p.session!=="after_hours"),after=s.values.filter(p=>p.session==="after_hours");
  root.append(svg("path",{d:chartPath(regularPoints,x,y),fill:"none",stroke:colors[s.key],"stroke-width":s.key==="etf"?2.4:1.5,"data-series":s.key,"data-session":"regular"}));
  if(after.length)root.append(svg("path",{d:chartPath(after,x,y),fill:"none",stroke:colors[s.key],"stroke-width":1.5,"stroke-dasharray":"4 4","data-series":s.key,"data-session":"after_hours"}));
  for(const p of regularPoints.filter(p=>p.session==="closing_auction"))root.append(svg("circle",{cx:x(p.at),cy:y(p.value),r:3,fill:colors[s.key],"data-session":"closing_auction"}));
  const last=s.values.at(-1);if(last)root.append(svg("circle",{cx:x(last.at),cy:y(last.value),r:2.5,fill:colors[s.key],"data-series-end":s.key}));
  addLegend((s.key==="etf"?data.plan.symbol.slice(2):refNames[s.key][0])+(after.length?" · 含盘后实价":""),colors[s.key]);
 }}
 for(const time of ["09:30","10:30","11:30","14:00","15:00"]){const at=day+"T"+time+":00+08:00";root.append(svg("text",{x:x(at),y:320,fill:"#a0aab6","font-size":10,"text-anchor":time==="09:30"?"start":time==="15:00"?"end":"middle"},time==="11:30"?"11:30 / 13:00":time));}
 $("chart-source").textContent=chartMode==="price"?"腾讯行情 · 已闭合K线 · 午休折叠连线，异常缺口断线":"北京时间 · "+(new Set(series.map(s=>s.baseline_at)).size===1?"共同起点归零":"各自首点归零（缺共同起点）")+"；午休折叠，外盘午休时段不展示；虚线为盘后实际报价，异常缺口不补线";

}
$("chart-price").addEventListener("click",()=>setChart("price"));$("chart-compare").addEventListener("click",()=>setChart("compare"));function setChart(mode){chartMode=mode;for(const [id,m]of [["chart-price","price"],["chart-compare","compare"]]){$(id).classList.toggle("selected",mode===m);$(id).setAttribute("aria-pressed",String(mode===m));}if(snapshot)renderChart(snapshot);}
function renderRecords(data){
 const root=$("records");root.replaceChildren();const rows=activeTab==="signals"?(data.signals||[]):(data.history||[]);
 $("record-last-heading").textContent=activeTab==="signals"?"触发依据":"成交结果";$("records-empty").hidden=rows.length>0;
 $("records-empty").textContent=activeTab==="signals"?"尚无信号。满足条件后会在这里显示。":"尚无实际成交登记。完成交易后可在右侧登记。";
 for(const record of rows.slice(0,60)){
  const core=record.purpose==="portfolio_rebalance",tr=node("tr");
  const type=activeTab==="signals"?(labels[record.kind]||record.kind):core?`核心调仓${record.action==="buy"?"买入":"卖出"}`:record.kept_reduction?"转为减仓":record.action==="buy"?"登记买入":"登记卖出";
  const typeCell=node("td");typeCell.append(node("span",type,"row-pill "+((record.action==="buy"||record.kind?.includes("BUY"))?"buy":(record.action==="sell"||record.kind?.includes("SELL"))?"sell":"")));
  let result=activeTab==="signals"?record.message:core?`核心调仓 · 佣金 ¥${fmt(record.fee,2)}`:record.round_net!==undefined?`本轮净额 ¥${fmt(record.round_net,2)}（已扣佣金）`:record.kept_reduction?"未完成T，保留减仓":`佣金 ¥${fmt(record.fee,2)} · 待完成回转`;
  if(core&&record.policy_violations?.length)result+=" · "+record.policy_violations.map(item=>typeof item==="string"?item:item.message||item.code).join("、");
  tr.append(node("td",shortTime(record.at)),typeCell,node("td",`${fmt(record.price??record.price_limit)} / ${record.quantity||record.kept_reduction||0}份`),node("td",result));root.append(tr);
 }
}
for(const [id,tab]of [["tab-signals","signals"],["tab-history","history"]]){$(id).addEventListener("click",()=>{activeTab=tab;$("tab-signals").classList.toggle("active",tab==="signals");$("tab-history").classList.toggle("active",tab==="history");$("tab-signals").setAttribute("aria-selected",String(tab==="signals"));$("tab-history").setAttribute("aria-selected",String(tab==="history"));if(snapshot)renderRecords(snapshot);});}
$("open-fill").addEventListener("click",()=>{
 if(!snapshot)return;
 requestId=crypto.randomUUID();fillPlanId=selectedPlanId;fillPlanRevision=snapshot.plan_revision;
 $("fill-error").textContent="";$("fill-confirm").checked=false;
 const position=snapshot.state?.position,core=isPortfolioPlan(snapshot.plan)&&!position;
 fillPurpose=core?"portfolio_rebalance":"";
 if(core){
  const allocation=portfolioAllocation(snapshot),event=portfolioEvent(snapshot);
  $("fill-action").value=["buy","sell"].includes(allocation.action)?allocation.action:"";
  const quantity=event?.quantity??portfolioRemaining(allocation);
  $("fill-quantity").value=Number(quantity)>0?quantity:"";$("fill-quantity").removeAttribute("max");
  $("fill-plan-hint").textContent=`核心调仓 · ${portfolioAction(allocation)} · 剩余计划 ${portfolioRemaining(allocation)}份`+(event?.price_limit?` · 参考限价 ${fmt(event.price_limit)}`:"")+"。逐笔填写实际分批成交；系统保留与计划不一致的成交记录。";
 }else{
  $("fill-action").value=position?.side==="long"?"sell":"buy";
  $("fill-quantity").value=position?.quantity||snapshot.plan.trade_quantity||500;
  $("fill-quantity").max=position?.quantity||snapshot.plan.max_trade_quantity;
  $("fill-plan-hint").textContent=position?"登记已有T仓的实际退出成交。":"登记实际T成交后跟踪本轮退出。";
 }
 $("fill-price").value="";$("fill-dialog").showModal();
});$("close-fill").addEventListener("click",()=>$("fill-dialog").close());
$("fill-form").addEventListener("submit",async e=>{
 e.preventDefault();if(!$("fill-confirm").checked)return;
 const button=$("fill-submit");button.disabled=true;$("fill-error").textContent="";
 try{
  await api("/api/fills",{action:$("fill-action").value,price:Number($("fill-price").value),quantity:Number($("fill-quantity").value),request_id:requestId,plan_id:fillPlanId,plan_revision:fillPlanRevision,...(fillPurpose?{purpose:fillPurpose}:{})});
  $("fill-dialog").close();toast(fillPurpose?"核心调仓成交已登记，剩余计划将同步更新。":"实际成交已登记，监控将在下一轮跟踪。");await refresh();
 }catch(err){$("fill-error").textContent=err.message;}finally{button.disabled=false;}
});
$("keep-reduction").addEventListener("click",async()=>{if(!confirm("确认本轮反T未买回，并将已卖份额保留为减仓？"))return;try{await api("/api/fills",{action:"keep_reduction",request_id:crypto.randomUUID(),plan_id:selectedPlanId});toast("已记录减仓，本轮不计算T利润。");await refresh();}catch(err){toast(err.message);}});
(async()=>{try{const session=await api("/api/session");csrf=session.csrf;$("account-name").textContent=session.username;showApp();await refresh();}catch{showLogin();}})();setInterval(()=>{if(!document.hidden)refresh();},3000);document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh();});

let jumpToDetail=false;
function choosePlan(id){
 $("fill-dialog").close();
 selectedPlanId=id;
 jumpToDetail=true;
 if(snapshot?.plan_id===id){render(snapshot);return;}
 $("plan-workspace").hidden=true;
 $("notice").textContent="正在读取标的详情…";
 refresh();
}
const renderPool=createPool(choosePlan);
function renderPlanSelection(data){
 const plans=data.plans||[];if(!filterDate)filterDate=data.plan.plan_date;
 const options=plans.filter(p=>p.config.plan_date===filterDate).sort((a,b)=>a.config.symbol.localeCompare(b.config.symbol));
 if(!options.some(p=>p.id===selectedPlanId))selectedPlanId=options.find(p=>p.analysis?.decision?.selected===p.config.symbol)?.id||options.find(p=>p.id===data.plan_id)?.id||options[0]?.id||"";
 $("filter-date").value=filterDate;const select=$("filter-plan");select.replaceChildren();
 for(const p of options){const option=node("option",`${p.config.name||p.config.symbol} · ${p.config.symbol.slice(2)} · ${{draft:"草稿",published:"已发布",archived:"已归档"}[p.status]}`);option.value=p.id;select.append(option);}select.value=selectedPlanId;
 renderPool(options,data.account,selectedPlanId,filterDate);
 const cfg=options.find(p=>p.id===selectedPlanId)?.config;
 $("pool-strategy").textContent=cfg?(isPortfolioPlan(cfg)?portfolioName(cfg):"日内交易计划"):"暂无计划";
 $("pool-cutoff").textContent=cfg?.allocation?.price_cutoff?"价格截至 "+cfg.allocation.price_cutoff:"";
 $("plan-date").textContent="计划 "+filterDate;
 document.querySelector(".automation-panel").hidden=data.plan.plan_date!==filterDate;
 $("plan-workspace").hidden=!selectedPlanId||data.plan_id!==selectedPlanId;$("no-plan").hidden=!!selectedPlanId;
 if(!selectedPlanId){$("notice").textContent=`${filterDate} 尚无自动计划，请等待盘前分析或选择其他日期。`;$("selected-status").textContent="无计划";return false;}
 const selected=plans.find(p=>p.id===selectedPlanId);$("selected-status").textContent={draft:"草稿",published:"已发布",archived:"已归档"}[selected.status];
 if(data.plan_id!==selectedPlanId){$("notice").textContent="正在读取标的详情…";setTimeout(refresh,0);return false;}
 if(jumpToDetail){
   jumpToDetail=false;
   requestAnimationFrame(()=>{$("instrument").focus({preventScroll:true});$("notice").scrollIntoView({block:"start"});});
 }
 return true;
}
$("filter-date").addEventListener("change",()=>{$("fill-dialog").close();jumpToDetail=false;filterDate=$("filter-date").value;selectedPlanId="";if(snapshot)render(snapshot);});
$("filter-plan").addEventListener("change",()=>choosePlan($("filter-plan").value));
let accountEditing=null,researchFetchAt=0,researchFetchKey="",researchLoading=false;
const analysisCache=new Map();
function researchKey(data){return `${data.plan_id}/${data.plan.plan_date}/${data.plan.analysis_id||""}/${data.plan_revision||0}`;}
const pct=v=>v===null||v===undefined?"—":`${(Number(v)*100).toFixed(2)}%`;
function renderAutomation(data){
 const g=data.generation||{},a=data.account;
 const policy=data.strategy_policy;$("strategy-policy-note").hidden=!policy?.version;
 $("strategy-policy-note").textContent=policy?.version?`${policy.name||portfolioName({portfolio_policy:policy.version})}自 ${policy.effective_date||"生效日待确认"} 启用。所选计划按其当日规则展示。`:"";
 $("generation-status").textContent=({complete:"分析完成",failed:"分析失败 · 暂停新入场",running:"正在分析",not_generated:"等待盘前分析"})[g.status]||g.status||"等待分析";
 $("generation-summary").textContent=g.summary||g.message||"每天从实际持仓与可用资金出发，获取前一交易日行情、最新消息和海外市场，再由模型分析并经过资金风控校验。";
 $("generation-time").textContent=g.finished_at?`生成 ${shortTime(g.finished_at)} · 数据截至 ${g.data_cutoff||"—"}${g.model?.model?" · 模型 "+g.model.model+(g.model.fallback_used?"（备用）":""):""}`:"08:55 开始，09:00 / 09:05 失败重试";
 if(g.model?.skill_usage?.skills?.length)$("generation-time").textContent+=" · 分析规则 "+g.model.skill_usage.skills.map(s=>s.name).join(" / ")+"（ETF适配）";
 if(!g.finished_at&&data.model_policy)$("generation-time").textContent+=` · 首选 ${data.model_policy.primary_model} / 备用 ${data.model_policy.fallback_model}`;
 $("account-cash").textContent=a?`¥${fmt(a.cash,2)}`:"待配置";$("account-floor").textContent=a?`¥${fmt(a.nav_floor,2)}`:"待配置";
 $("account-confirmed").textContent=a?`${shortTime(a.confirmed_at)} · 已投影${a.projected_fills}笔成交`:"请先核对持仓与资金";
}
function renderResearch(data){
 const a=data.selected_analysis,root=$("research-content");root.replaceChildren();$("research-sources").replaceChildren();
 if(isPortfolioPlan(data.plan)){renderPortfolioResearch(data);return;}
 if(!a){root.append(node("p","该计划尚无自动分析依据。盘前任务完成后会显示技术、消息、行业驱动与交易理由。","muted"));return;}
 if(a.execution_status){const e=a.execution_status,box=node("article");box.append(node("h3","最终执行状态 · 程序核验"),node("p",e.entry_enabled?`允许条件入场，每笔${e.planned_quantity}份；仍须通过实时信号确认。`:`观望：禁止新增T仓。${e.disabled_reasons.join("；")}。模型条件场景不代表已取得入场许可。`));const d=e.candidate_constraints,last=d?.evaluated_lots?.at(-1);if(last)box.append(node("p",`已核验${last.quantity}份：现金${last.checks.cash?"通过":"未通过"}，压力损失${last.checks.risk?"通过":"未通过"}，扣费后目标收益${last.checks.net_reward?"为正":"不为正"}；净收益风险比 ${fmt(last.reward_risk,3)}，要求至少 ${d.limits.minimum_reward_risk}。`));root.append(box);}
 if(data.plan.intraday_replan){const r=data.plan.intraday_replan,box=node("article");box.append(node("h3","跳空后日内重规划"),node("p",`新基准 ${r.basis_price}，双源闭合线截至 ${shortTime(r.cutoff)}，发布 ${shortTime(r.published_at)}；旧开盘跳空记录保留。新版本必须等待发布后闭合线，并继续执行1%基准偏离及原资金/费用门槛。`));root.append(box);}
 if(a.risk_policy){const box=node("article");box.append(node("h3","风险标签与实时确认"),node("p",`模型置信度：${{low:"低",medium:"中",high:"高"}[a.risk_policy.model_confidence]||"未记录"}，作为风险提示。最终入场须逐项确认，不按该标签关闭全天。`));for(const t of a.risk_policy.tags||[])box.append(node("p",`${t.label}：${t.action==="live_confirmation"?"盘中逐项确认":t.action==="observation_only"?"持续提示，不能声称已消除":"保留提示"}${t.note?"。"+t.note:""}`));root.append(box);}
 if(a.wyckoff_analysis){const box=node("article");box.append(node("h3","新版威科夫分析 · 周线看方向"));for(const [key,title]of [["weekly_direction","周线方向"],["background","日线背景"],["price_volume","量价证据"],["test","等待测试"],["follow_through","跟随确认"],["invalidation","失效处理"]])box.append(node("p",`${title}：${a.wyckoff_analysis[key]||"未记录"}`));root.append(box);}
 const weekly=a.wyckoff_evidence?.weekly;if(weekly){const box=node("article"),names={demand:"偏强：正T方向",supply:"偏弱：反T方向",range:"区间：双向条件",unknown:"证据不足：观望"};box.append(node("h3","周线量价与K线"),node("p",`${names[weekly.background]||weekly.background}；已完成周截至 ${weekly.as_of||"暂无"}，数据截至 ${weekly.source_cutoff}，${weekly.cross_source_verified?"双源方向一致":"双源验证不足"}。`));const last=weekly.completed_bars?.at(-1);if(last)box.append(node("p",`末根完整周K：开 ${fmt(last.open)} / 高 ${fmt(last.high)} / 低 ${fmt(last.low)} / 收 ${fmt(last.close)}；相对量 ${fmt(weekly.features?.relative_volume,2)}；实体 ${fmt(last.candle?.body)}，上影 ${fmt(last.candle?.upper_shadow)}，下影 ${fmt(last.candle?.lower_shadow)}。`));if(weekly.current_week)box.append(node("p",`本周未完成：截至 ${weekly.current_week.date}，已有 ${weekly.current_week.sessions}个交易日，仅作变化观察，不直接与完整周比较成交量。`));root.append(box);}
 for(const [key,title]of [["technical","技术面"],["news","消息面"],["fundamental","行业与基金结构"],["rationale",a.rationale_source==="computed_constraints"?"程序核验理由":"模型条件研究理由"]]){const article=node("article");article.append(node("h3",title),node("p",a[key]||"资料不足"));root.append(article);}
 if(a.reference_policy_update){const update=node("article");update.append(node("h3","参照方案维护更新"),node("p",a.reference_policy_update.reason),node("p",a.reference_policy_update.structure));root.append(update);}
 const risks=[...(a.risks||[]),...(a.disabled_reasons||[])];if(risks.length){const box=node("article",undefined,"research-risks");box.append(node("h3",a.enabled?"风险与失效条件":"观望 / 暂停原因"));for(const r of risks)box.append(node("p",r));root.append(box);}
 const c=a.chosen_candidate;if(c)$("research-sources").append(node("span",`候选：${c.label} · 单标的份额上限 ${c.cap} · ${c.cap?"压力损失预估 ¥"+fmt(c.risk?.stress_loss,2):"未批准交易份额；具体原因见程序核验"} · 置信度 ${{low:"低",medium:"中",high:"高"}[a.confidence]||"—"}`));
 for(const [role,validation] of Object.entries(a.reference_validation||{})){const name=data.plan_references?.[role]?.name||role;const values=Object.entries(validation.windows||{}).map(([days,v])=>`${days}日相关 ${v.correlation==null?"不足样本":fmt(v.correlation,2)}${v.sources_agree?(v.supports_configured_sign?"（双源方向支持）":"（双源不支持配置方向）"):"（双源验证不足）"}`).join("；");if(values)$("research-sources").append(node("span",`${name}：${values}。日收益相关不证明日内择时有效。`));}
 renderNewsSources(data,analysisCache.get(researchKey(data)));
}
function renderNewsSources(data,analysis){
 const root=$("research-sources");for(const n of Object.values(analysis?.news||{})){for(const item of n.items||[]){if(!data.selected_analysis?.evidence_ids?.includes(item.id))continue;const link=node("a",`${item.id} · ${item.title} · ${shortTime(item.at)}`);try{const u=new URL(item.url);if(!["http:","https:"].includes(u.protocol))continue;link.href=u.href;}catch{continue;}link.target="_blank";link.rel="noopener noreferrer";root.append(link);}}
}
function renderDecision(data){
 if(isPortfolioPlan(data.plan)){renderPortfolioDecision(data);return;}
 const report=data.report,root=$("decision-reasons");root.replaceChildren();$("decision-at").textContent=`本轮 ${clock(report.at)} · 原始记录保留`;
 const pv=report.wyckoff;if(pv){const names={demand:"需求占优",supply:"供应占优",range:"区间/分歧",unknown:"证据不足"};root.append(node("span",`标的量价：${names[pv.background]||pv.background} · 闭合线 ${clock(pv.as_of)} · 新结构${pv.new_structures_mode==="active"?"启用":"影子观察"}`,"condition"));for(const c of pv.candidates||[])root.append(node("span",`观察 ${c.kind} · 确认 ${clock(c.confirmed_at)} · 非买卖通知 · ${c.blocked_by?.length?"仍有校验未通过":"等待最终风控"}`,"condition pending"));}
 if(report.position_evidence)root.append(node("span",`持仓依据：${report.position_evidence.reason}`,"condition"));
 for(const r of report.reasons||[])root.append(node("span",`${r.passed?"✓":"·"} ${r.label}`,"condition "+(r.passed?"passed":"pending")));
 if(!report.reasons?.length)root.append(node("span","开市后记录每轮判断；没有采样的历史时段不会补造信号。","muted"));
 const availability=report.reference_availability;if(availability?.excluded_roles?.length)root.append(node("span",`韩国行情降级：${availability.excluded_roles.map(k=>report.reference_health?.[k]?.name||k).join("、")}本轮不计分、不阻断核心信号；不重分配权重，评分门槛${availability.threshold}不变`,"condition pending"));
 for(const [side,item] of Object.entries(report.entry_checks||{})){const names={score:"联动评分",price_zone:"计划价格区间",closed_pattern:"闭合形态",primary_veto_passed:"主参照未反向突破",zone_touched:"观察区已触及",direction_allowed:"盘前方向允许",execution_quality:"盘口与扣费盈亏比",own_price_volume:"标的自身量价",weekly_direction:"周线允许方向"};const failed=Object.entries(item.checks).filter(([,v])=>!v).map(([k])=>names[k]||k);root.append(node("span",`${side==="long"?"正T":"反T"}：${failed.length?"等待 "+failed.join("、"):"条件通过，继续校验组合风控"}`,"condition "+(failed.length?"pending":"passed")));}
 for(const h of Object.values(report.reference_health||{}))root.append(node("span",`${h.name}：${h.reason}${h.quote_age_seconds!=null?` · 报价年龄 ${h.quote_age_seconds}秒`:""}${h.aligned_bar?` · 共同窗口 ${clock(h.aligned_bar)}`:""}`,"condition "+(h.code==="ready"?"passed":"pending")));
 const confirm=report.risk_confirmation;if(confirm){const names={score:"联动评分",price_zone:"价位",closed_pattern:"闭合形态",primary_veto_passed:"主参照否决",own_price_volume:"标的量价",weekly_direction:"周线方向",direction_allowed:"计划方向",execution_quality:"盘口与费用",quote_fresh:"报价时效",references_ready:"共同闭合窗口",effective:"生效时间",entry_time:"入场时段",plan_enabled:"计划许可",position_free:"未完成T仓",daily_round:"当日轮次",portfolio:"组合资金"};for(const [side,item]of Object.entries(confirm.sides||{}))root.append(node("span",`${side==="long"?"正T":"反T"}实时风险确认：${item.entry_ready?"当前条件通过，仍以通知账本为准":"等待 "+(item.failed_checks||[]).map(k=>names[k]||k).join("、")}${item.portfolio_status==="pending"?"；组合核验尚未完成":""}`,"condition "+(item.entry_ready?"passed":"pending")));}
 for(const [side,setup] of Object.entries(report.entry_setup||{}))root.append(node("span",`${side==="long"?"正T":"反T"}触区确认：${setup.reason}${setup.price_band?` · 有效范围 ${fmt(setup.price_band[0])}–${fmt(setup.price_band[1])}`:""}`,"condition "+(setup.price_accepted?"passed":"pending")));
 const back=report.buyback_evidence;if(back)root.append(node("span",`反T回补：${back.reason}${back.estimated_net!==undefined?` · 估算扣费净价差 ¥${fmt(back.estimated_net,2)}`:""}`,"condition "+(back.passed?"passed":"pending")));
 const gap=report.gap_check;if(gap)root.append(node("span",`价格基准：${gap.basis==="intraday_closed_bar"?"日内已核验闭合线":"原开盘"} · ${gap.reason}`,"condition "+(gap.passed?"passed":"pending")));
 const repl=report.intraday_replan_status;if(repl?.status){const names={waiting:"等待数据/成本条件",running:"正在重新评估",published:"新版本已发布",model_observe:"重评估后继续观望",rejected:"新候选未获放行",failed:"重评估执行失败"};root.append(node("span",`自动重规划：${names[repl.status]||repl.status}${repl.message?" · "+repl.message:""} · 已请求模型${repl.attempts||0}次`,"condition pending"));}
 const budget=report.portfolio_risk?.risk_budget;if(budget)for(const [side,item] of Object.entries(budget.sides||{}))root.append(node("span",`${side==="long"?"正T":"反T"}组合预算：压力损失 ¥${fmt(item.stress_loss,2)} · 可用上限 ¥${fmt(budget.candidate_cap,2)}${item.failed_checks?.length?" · 未通过 "+item.failed_checks.map(k=>({configured:"计划方向",holding:"底仓",reservations_valid:"已有T仓核算",book_valid:"盘口",daily_budget:"当日额度",nav_floor:"账户亏损额度",asset_budget:"标的额度",cash:"现金"}[k]||k)).join("、"):""}`,"condition "+(item.passed?"passed":"pending")));
 const risk=report.portfolio_risk;$("decision-risk").textContent=(report.entry_rejection?report.entry_rejection+"。":"")+(risk?`${risk.reason}${risk.cash?` · 可用现金 ¥${fmt(risk.cash,2)}`:""}${risk.budgets?` · 实时净值 ¥${fmt(risk.budgets.nav,2)} · 距净值底线 ¥${fmt(risk.budgets.remaining_loss_budget,2)}`:""}`:"先校验报价时效、参照同步和形态，再判断信号；已登记T仓单独跟踪退出。");
}
async function refreshResearch(data){
 const key=researchKey(data);if(researchLoading||(key===researchFetchKey&&Date.now()-researchFetchAt<60000))return;
 researchLoading=true;researchFetchKey=key;researchFetchAt=Date.now();
 try{
  const [review,evaluations,analysis]=await Promise.all([api('/api/review?date='+data.plan.plan_date),api('/api/evaluations?date='+data.plan.plan_date+'&plan_id='+encodeURIComponent(data.plan_id)),api('/api/analysis?date='+data.plan.plan_date)]);
  if(!snapshot||researchKey(snapshot)!==key)return;
  renderReview(review,data.plan_id);
  const rows=$("decision-history");rows.replaceChildren();for(const r of (evaluations.items||[]).slice(0,30)){const tr=node("tr"),report=r.report;const reason=report.portfolio_risk?.reason||(report.events||[]).map(e=>e.message).join("；")||(report.reasons||[]).filter(x=>!x.passed).map(x=>typeof x==="string"?x:x.label+"未满足").join("；");tr.append(node("td",clock(r.at)),node("td",statuses[report.status]||report.status),node("td",`${fmt(report.price)} / ${report.score??"—"}`),node("td",reason));rows.append(tr);}
  analysisCache.set(key,analysis);if(analysisCache.size>20)analysisCache.delete(analysisCache.keys().next().value);
  renderResearch(snapshot);
 }catch(err){researchFetchAt=0;$("review-status").textContent="复盘记录读取失败";}finally{researchLoading=false;}
}
function renderReview(review,planId){
 $("review-status").textContent=review.status==="complete"?`已生成 ${clock(review.generated_at)}${review.coverage_corrected_at?` · 覆盖率复核 ${clock(review.coverage_corrected_at)}`:""}`:review.status==="no_data"?"当日暂无采样":"等待15:15复盘";
 const root=$("review-metrics");root.replaceChildren();const asset=(review.assets||[]).find(a=>a.plan_id===planId);
 if(asset?.portfolio_rebalance||(typeof snapshot!=="undefined"&&isPortfolioPlan(snapshot?.plan)&&snapshot?.plan_id===planId&&!snapshot.state?.position)){renderPortfolioReview(review,asset);return;}
 const assetOpinion=(review.model_review?.assets||[]).find(a=>a.symbol===asset?.symbol);renderSignalAlignment(asset);
 for(const [label,s]of [["真实成交",asset?.actual],["信号模拟（含假设）",asset?.simulated]]){const box=node("article");box.append(node("h3",label),node("strong",s?`¥${fmt(s.net,2)}`:"—"),node("p",s?`${s.completed_rounds}笔完整回转 · 胜率 ${pct(s.win_rate)} · 入场金额收益率 ${pct(s.return_on_entry_notional)}`:"尚无完整数据"));root.append(box);}
 $("review-summary").textContent=asset?.signal_alignment?.conclusion||assetOpinion?.summary||review.summary||"收盘后根据当天分时与留档信号自动生成；未成交信号不计入真实收益。";
 const detail=$("review-detail");detail.replaceChildren();if(assetOpinion?.summary)detail.append(node("p","模型解读："+assetOpinion.summary));if(asset){detail.append(node("p",`${asset.samples}轮实时判断 · ${asset.bars.length}根五分钟线 · ${asset.data_complete?"分时截至收盘":"行情/采样存在缺口"}`,"small muted"));for(const t of asset.simulated.trades||[])detail.append(node("p",`模拟 ${t.side==="long"?"正T":"反T"}：${clock(t.entry_at)} ${fmt(t.entry_price)} → ${t.exit_at?clock(t.exit_at)+" "+fmt(t.exit_price):"未完成退出"}；MFE ${pct(t.mfe)} / MAE ${pct(t.mae)}。${t.assumption}`,"small"));}
 const skillMeta=(review.model?.per_asset||[]).find(m=>m.symbol===asset?.symbol)?.skill_usage;if(skillMeta?.skills?.length)detail.append(node("p","本次模型已载入："+skillMeta.skills.map(s=>`${s.name} (${s.version.slice(7,15)})`).join(" / ")+"。使用ETF适配范围；附带脚本未自动执行。","small muted"));
 if(asset?.risk_confirmation_summary?.evaluated_samples){const r=asset.risk_confirmation_summary;detail.append(node("p",`实时风险确认留档 ${r.evaluated_samples} 轮；条件全部通过样本：正T ${r.ready_samples.long||0}，反T ${r.ready_samples.short||0}。${r.note}`,"small muted"));}
 if(asset?.wyckoff_shadow){const w=asset.wyckoff_shadow;detail.append(node("p",`量价影子观察：${w.unique_candidates}个去重结构候选，${w.warning_count}个预警。${w.note}`,"small muted"));for(const c of w.candidates||[])detail.append(node("p",`${c.kind}：预警 ${clock(c.warning_at)} → 测试 ${clock(c.test_at)} → 确认 ${clock(c.confirmed_at)}；未视为真实成交。`,"small"));}
 if(asset){for(const t of asset.actual.trades||[])detail.append(node("p",`真实成交：${shortTime(t.entry_at)} ${fmt(t.entry_price)} → ${shortTime(t.exit_at)} ${fmt(t.exit_price)}，${t.quantity}份，扣费净额 ¥${fmt(t.net,2)}。`));const h=asset.hindsight;if(h){for(const [key,label]of [["long","事后正T最大价差"],["reverse","事后反T最大价差"]]){const p=h[key];if(p.buy_at&&p.sell_at)detail.append(node("p",`${label}：买 ${clock(p.buy_at)} / ${fmt(p.buy)}，卖 ${clock(p.sell_at)} / ${fmt(p.sell)}，毛价差 ${pct(p.gross_fraction)}。仅作事后观察，不计入胜率。`,"small muted"));}}}
 if(asset?.signal_gate_summary){const g=asset.signal_gate_summary,c=g.condition_pass_counts||{};detail.append(node("p",`信号门槛诊断：采样价格 ${g.observed_price_range?g.observed_price_range.map(v=>fmt(v)).join("—"):"无数据"}；买区命中 ${c.buy_price_zone||0} 次，卖区命中 ${c.sell_price_zone||0} 次，W底确认 ${c.w_bottom_confirmed||0} 次，M顶确认 ${c.m_top_failed||0} 次。各项分别计数，不代表同时满足。盘前允许方向 ${Object.keys(g.allowed_side_sample_counts||{}).map(x=>x||"观望").join("、")}。${g.note}`,"small muted"));}
 for(const x of assetOpinion?.findings||[])detail.append(node("p",x));for(const x of assetOpinion?.improvements||[])detail.append(node("p","待验证改进："+x));
 if(asset){for(const [label,s]of [["真实",asset.actual],["模拟",asset.simulated]]){if(!s)continue;detail.append(node("p",`${label}：总入场 ${s.total_entries??s.completed_rounds}，未结束 ${s.unresolved_rounds??0}，转减仓 ${s.converted_reductions??0}，完成率 ${pct(s.completion_rate)}；胜率参考区间 ${s.win_rate_wilson95?s.win_rate_wilson95.map(pct).join("—"):"无样本"}；每轮净收益 ¥${fmt(s.net_expectancy_per_round,2)}，盈利因子 ${s.profit_factor??"不可计算"}。${s.sample_note||""}`,"small muted"));}const forward=asset.forward_signal_scores;if(forward)for(const [minutes,s]of Object.entries(forward.horizons_minutes))detail.append(node("p",`${minutes}分钟信号前向观察：${s.evaluated}条可评价，净价差为正 ${pct(s.positive_rate)}，${s.missing}条缺数据；独立于真实成交胜率。`,"small muted"));}
 if(review.portfolio)detail.append(node("p",`账户当日估值变动 ¥${fmt(review.portfolio.daily_pnl,2)} / ${pct(review.portfolio.daily_return)}。${review.portfolio.note}`,"small muted"));
 if(review.methodology)detail.append(node("p",review.methodology.join("。"),"small muted"));
}
function renderPortfolioReview(review,asset){
 const core=asset?.portfolio_rebalance||{},root=$("review-metrics"),detail=$("review-detail");root.replaceChildren();detail.replaceChildren();$("review-alignment").hidden=true;
 const fills=core.fills||(snapshot?.history||[]).filter(item=>item.purpose==="portfolio_rebalance");
 const fees=core.fees??fills.reduce((sum,item)=>sum+Number(item.fee||0),0);
 for(const [title,value]of [["核心调仓成交",`${core.recorded_fill_count??fills.length}笔`],["调仓佣金",`¥${fmt(fees,2)}`]]){const box=node("article");box.append(node("h3",title),node("strong",value));root.append(box);}
 $("review-summary").textContent=`核心组合复盘 · 调仓通知 ${core.notified_count??core.signals?.length??0}条 · 已登记 ${core.recorded_fill_count??fills.length}笔核心成交（无T利润）。`;
 const allocation=core.allocation||portfolioAllocation(snapshot||{});
 const observation=asset?.intraday_observer;if(observation?.paper){const paper=observation.paper;detail.append(node("h3","日内T纸面复盘"),node("p",`回转 ${paper.completed_rounds}轮 · 扣费净额 ¥${fmt(paper.net,2)} · 未结束 ${paper.unresolved_count}笔 · 现金和仓位延续至下一交易日`));for(const trade of paper.paper_trades||[])detail.append(node("p",`${shortTime(trade.entry_at)} → ${shortTime(trade.exit_at)} · ${trade.side==="long"?"正T":"反T"} ${trade.quantity}份 · 纸面净额 ¥${fmt(trade.net,2)}`));detail.append(node("p",`增量账本与盘后重放 ${observation.live_replay_state_matches==null?"待完整数据核对":observation.live_replay_state_matches?"一致":"存在差异，需核查采样与状态"}`));}
 detail.append(node("p",`${portfolioAction(allocation)} · 目标 ${fmt(Number(allocation.target_weight??.2)*100,0)}% · 前收盘参考 ${fmt(allocation.reference_close)} · 价格截至 ${allocation.price_cutoff||"等待核验"}`));
 const coverage=asset?.data_coverage;
 if(coverage)detail.append(node("p",`5分钟K线 ${coverage.present_count}/${coverage.expected_count} 根 · ${coverage.complete?"齐全":"待核对"}${coverage.session_notice?` · ${coverage.session_notice.retrospective?"盘后复核公告":"公告确认"} ${coverage.session_notice.verified_session_start} 复牌，已扣除 ${coverage.excluded_halt_bar_count} 个停牌时段闭合点`:""}`,"small muted"));
 for(const fill of fills)detail.append(node("p",`${shortTime(fill.at)} · 核心调仓${fill.action==="buy"?"买入":"卖出"} ${fill.quantity}份 · 实际成交 ${fmt(fill.price)} · 佣金 ¥${fmt(fill.fee,2)}`));
 if(!fills.length)detail.append(node("p","当前没有已登记的核心调仓成交。","small muted"));
 if(review.portfolio)detail.append(node("p",`账户当日估值变动 ¥${fmt(review.portfolio.daily_pnl,2)} / ${pct(review.portfolio.daily_return)}。${review.portfolio.note||""}`,"small muted"));
}
function renderSignalAlignment(asset){
 const root=$("review-chart"),rows=$("review-alignment-rows"),actions=$("review-actions");root.replaceChildren();rows.replaceChildren();actions.replaceChildren();const a=asset?.signal_alignment;$("review-alignment").hidden=!a;if(!a)return;
 const s=a.summary,c=s.signal_classifications||{};$("review-alignment-summary").textContent=`${asset.name} ${asset.symbol.slice(2)}：已发送买卖信号 ${s.signal_count} 个；价格与分时不符 ${a.signals.filter(p=>p.price_chart_consistent===false).length} 个，原规则复算不符 ${a.signals.filter(p=>p.original_rule_reproduced===false).length} 个，接近事后转折 ${c.near_retrospective_turn||0} 个，风控退出 ${c.risk_exit_not_turn_target||0} 个；事后转折未对应 ${s.unmatched_turn_count} 个。后者需查原因，不直接认定漏报。`;
 $("review-chart-legend").textContent="绿实点：买入通知；红实点：卖出通知；灰方点：止损或时间退出；金色空心点：事后转折对照（使用未来K线）。走势为5分钟收盘线，午休折叠连线，异常缺口断线；转折匹配不是预测准确率或盈利胜率；发送以通知通道接受为准，不代表手机已收到。费用对照使用计划份额；观望标的用不超过底仓的1000份示例，不代表允许交易。";
 const bars=asset.bars||[];if(bars.length){
  const left=16,right=860,top=18,bottom=264;const prices=[...bars.flatMap(b=>[b.high,b.low]),...a.signals.map(p=>p.price).filter(v=>v!=null)];let min=Math.min(...prices),max=Math.max(...prices);const pad=Math.max((max-min)*.15,.003);min-=pad;max+=pad;
  const x=t=>left+(chartTradingMinute(t)-570)/240*(right-left),y=v=>bottom-(v-min)/(max-min)*(bottom-top);
  for(let i=0;i<4;i++){const value=min+(max-min)*i/3;root.append(svg("line",{x1:left,x2:right,y1:y(value),y2:y(value),stroke:"#edf0f4"}),svg("text",{x:right+8,y:y(value)+4,fill:"#738195","font-size":11},fmt(value)));}
  root.append(svg("path",{d:chartPath(bars.map(b=>({at:b.at,value:b.close})),x,y),fill:"none",stroke:"#397e6d","stroke-width":2,"data-review-series":asset.symbol}));
  for(const p of a.retrospective_turns){const marker=svg("circle",{cx:x(p.at),cy:y(p.price),r:6,fill:"white",stroke:"#bd9161","stroke-width":2,"data-review-turn":p.id});marker.append(svg("title",{},`事后${p.action==="buy"?"低":"高"}点 ${clock(p.at)} ${fmt(p.price)}；${clock(p.confirmed_after)}后才可确认`));root.append(marker);}
  for(const p of a.signals){if(p.price==null)continue;const risk=p.classification==="risk_exit_not_turn_target",color=risk?"#738195":p.action==="buy"?"#17846b":"#d45e52";const marker=svg(risk?"rect":"circle",risk?{x:x(p.quote_at||p.at)-4,y:y(p.price)-4,width:8,height:8,fill:color,"data-review-signal":p.id}:{cx:x(p.quote_at||p.at),cy:y(p.price),r:4,fill:color,stroke:"white","stroke-width":1,"data-review-signal":p.id});marker.append(svg("title",{},`${labels[p.kind]||p.kind} ${clock(p.at)} ${fmt(p.price)}；原始已发送通知`));root.append(marker);}
  for(const [minute,label]of [[570,"09:30"],[630,"10:30"],[690,"11:30 / 13:00"],[840,"14:00"],[900,"15:00"]])root.append(svg("text",{x:left+(chartTradingOffset(minute)-570)/240*(right-left),y:294,fill:"#738195","font-size":10,"text-anchor":minute===570?"start":"middle"},label));
 }
 const descriptions={price_chart_mismatch:"价格与分时范围不符",rule_replay_mismatch:"原始规则未复现",insufficient_evidence:"证据不足",risk_exit_not_turn_target:"风控退出，按风控依据核对",near_retrospective_turn:"在事后转折对照窗口内",early_vs_retrospective_turn:"早于事后转折对照窗口",late_vs_retrospective_turn:"晚于事后转折对照窗口",additional_signal_same_turn:"同一转折附近的额外通知",no_retrospective_benchmark:"无可用事后转折对照"};
 const details=[...a.signals.map(p=>({at:p.at,price:p.price,type:labels[p.kind]||p.kind,result:descriptions[p.classification]||p.classification,reason:`价格核对：${p.price_chart_consistent==null?"缺K线，不能核实":p.price_chart_consistent?"一致":"不一致"}；原规则复算：${p.original_rule_reproduced==null?"缺采样，不能核实":p.original_rule_reproduced?"一致":"不一致"}${p.timing_delta_minutes!=null?`；相对转折 ${p.timing_delta_minutes>0?"+":""}${p.timing_delta_minutes}分钟`:""}；闭合线年龄 ${p.latency_evidence.closed_bar_age_seconds}秒、报价年龄 ${p.latency_evidence.quote_age_seconds}秒${p.latency_evidence.trigger_to_notification_seconds!=null?`；距本窗口首次判断触发 ${p.latency_evidence.trigger_to_notification_seconds}秒`:""}；版本 ${p.rule_version}${p.causes.length?"；"+p.causes.map(c=>c.reason).join("；"):""}`})),...a.unmatched_turns.map(t=>({at:t.at,price:t.price,type:`事后${t.action==="buy"?"低":"高"}点对照`,result:"没有对应买卖通知",reason:`${t.best_observed_sample.at?"最接近条件的当时采样 "+clock(t.best_observed_sample.at)+"：":""}${t.best_observed_sample.blockers.map(b=>b.reason).join("；")}`}))].sort((a,b)=>new Date(a.at)-new Date(b.at));
 for(const d of details){const tr=node("tr");tr.append(node("td",`${clock(d.at)} / ${fmt(d.price)}`),node("td",d.type),node("td",d.result),node("td",d.reason));rows.append(tr);}
 if(!details.length){const tr=node("tr"),td=node("td","当日没有已发送买卖信号或足够的连续转折对照；不据此判断策略有效。");td.colSpan=4;tr.append(td);rows.append(tr);}
 for(const item of a.improvements)actions.append(node("p",`${item.priority} · 待验证：${item.action}。${item.unmatched_turn_count!=null?`关联 ${item.unmatched_turn_count} 个未对应转折`: `关联 ${item.signal_count} 个信号`}；未自动修改交易规则。`,"small"));
 actions.append(node("p",a.policy.note,"small muted"));
}
function addHoldingRow(p={}){
 const tr=node("tr");
 for(const [key,value]of [["symbol",p.symbol?.slice(2)||""],["name",p.name||""],["quantity",p.quantity??0],["available_quantity",p.available_quantity??""],["cost",p.cost||""],["last_price",p.last_price||""]]){
  const td=node("td"),input=node("input");input.dataset.key=key;input.value=value;input.required=key!=="available_quantity";
  input.setAttribute("aria-label",({symbol:"ETF代码",name:"名称",quantity:"份额",available_quantity:"可卖份额（可选）",cost:"成本",last_price:"参考价格"})[key]);
  input.type=["quantity","available_quantity","cost","last_price"].includes(key)?"number":"text";
  if(input.type==="number"){
   const shares=key==="quantity"||key==="available_quantity";input.min=shares?"0":"0.001";input.step=shares?"100":"0.001";
   if(key==="available_quantity")input.max=p.quantity??0;
   if(key==="quantity")input.addEventListener("input",()=>{tr.querySelector('[data-key="available_quantity"]').max=input.value;});
  }else input.maxLength=key==="symbol"?6:40;
  td.append(input);tr.append(td);
 }
 const td=node("td"),button=node("button","移除","text-button");button.type="button";button.addEventListener("click",()=>tr.remove());td.append(button);tr.append(td);$("account-holdings").append(tr);
}
$("open-account").addEventListener("click",()=>{accountEditing=snapshot?.account||{cash:'0',other_assets:'0',initial_capital:'76000',max_loss_fraction:.2,holdings:[]};$("account-edit-cash").value=accountEditing.cash;$("account-edit-other").value=accountEditing.other_assets;$("account-edit-capital").value=accountEditing.initial_capital;$("account-edit-loss").value=Number(accountEditing.max_loss_fraction)*100;$("account-holdings").replaceChildren();for(const p of accountEditing.holdings)addHoldingRow(p);$("account-error").textContent="";$("account-dialog").showModal();});
$("close-account").addEventListener("click",()=>$("account-dialog").close());$("add-holding").addEventListener("click",()=>addHoldingRow());
$("account-form").addEventListener("submit",async e=>{e.preventDefault();const button=$("save-account");button.disabled=true;try{const holdings=[...$("account-holdings").children].map(tr=>{const p={};for(const input of tr.querySelectorAll('input'))p[input.dataset.key]=input.value;const code=p.symbol;if(!/^[15]\d{5}$/.test(code))throw new Error("ETF代码应为1或5开头的六位数字");p.symbol=(code[0]==='5'?'sh':'sz')+code;p.quantity=Number(p.quantity);if(p.available_quantity==="")delete p.available_quantity;else{p.available_quantity=Number(p.available_quantity);if(!Number.isInteger(p.available_quantity)||p.available_quantity<0||p.available_quantity%100||p.available_quantity>p.quantity)throw new Error("可卖份额须为不超过实际份额的100倍数，或留空待核实");}return p;});await api('/api/account',{revision:accountEditing.revision,account:{cash:$("account-edit-cash").value,other_assets:$("account-edit-other").value,initial_capital:$("account-edit-capital").value,max_loss_fraction:Number($("account-edit-loss").value)/100,holdings}});$("account-dialog").close();toast("账户已核对，后续分析使用新的持仓和资金。");await refresh();}catch(err){$("account-error").textContent=err.message;}finally{button.disabled=false;}});
