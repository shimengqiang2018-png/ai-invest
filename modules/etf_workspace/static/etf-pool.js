// Frozen plan data and live account quantities have different timestamps.
function poolRows(plans, account) {
  const held = new Map(account?.holdings?.map(h => [h.symbol, h.quantity]));
  return plans.map(({id, config: cfg, analysis, status}) => {
    const symbol = cfg.symbol, a = cfg.allocation || {}, d = analysis?.decision;
    const score = d?.scores?.[symbol] ?? null;
    const weight = a.target_weight == null ? null : Number(a.target_weight);
    const quantity = account ? held.get(symbol) ?? 0 : null;
    const trade = ['buy','sell'].includes(a.action) && a.planned_quantity > 0;
    let label = isPortfolioPlan(cfg) ? '组合标的' : '日内策略';
    if (isFixed60(cfg) && d?.weights) {
      if (!Object.hasOwn(d.weights, symbol)) label = '池外持仓';
      else if (symbol === 'sh511010') label = d.bond_eligible ? '防守入选' : '防守未入选';
      else if (d.selected === symbol) label = '动量入选';
      else if (d.stopped?.includes(symbol)) label = '触发退出';
      else if (cfg.plan_date < d.state?.cooldown?.[symbol]) label = '冷却中';
      else if (score !== null) label = '候选';
      else label = '未入围';
    }
    const change = trade ? (a.action === 'buy' ? '买入 ' : '卖出 ') + a.planned_quantity.toLocaleString('zh-CN')
      : a.action === 'hold' ? '不调仓' : a.action === 'buy' ? '待买入' : '—';
    return {id, symbol, name:cfg.name || symbol, score, weight, quantity, trade, label, change,
      action:a.action, blocked:!!a.blocked_reasons?.length, status};
  });
}

function createPool(onSelect) {
  const root = $('pool-rows'), search = $('pool-search'), sort = $('pool-sort');
  let rows = [], scope = 'all', selected = '', last = '', day;
  function draw() {
    const query = search.value.trim().toLowerCase();
    const matches = {all:()=>true, target:r=>r.weight>0, trade:r=>r.trade, held:r=>r.quantity>0};
    const visible = rows.filter(r=>matches[scope](r) && (r.name+r.symbol).toLowerCase().includes(query));
    visible.sort((a,b)=>{
      const code = a.symbol.slice(2).localeCompare(b.symbol.slice(2));
      if (sort.value === 'symbol') return code;
      const weight = (b.weight ?? -1) - (a.weight ?? -1);
      if (sort.value === 'weight') return weight || code;
      if (sort.value === 'score') return (b.score??-1)-(a.score??-1) || code;
      return weight || Number(b.trade)-Number(a.trade) || (b.score??-1)-(a.score??-1) || code;
    });
    $('pool-count').textContent = visible.length+' / '+rows.length+' 只';
    for (const btn of $('pool-filters').children) btn.setAttribute('aria-pressed',btn.dataset.scope===scope);
    root.replaceChildren();
    if (!visible.length) root.append(node('p','没有匹配的标的，请调整筛选或搜索条件。','empty'));
    for (const r of visible) {
      const btn=node('button',undefined,'pool-grid pool-row');
      btn.type='button';btn.dataset.id=r.id;btn.setAttribute('aria-current',r.id===selected);
      const title=node('span',undefined,'pool-name');
      title.append(node('strong',r.name),node('small',r.symbol.slice(2)));
      const state=node('span',r.label,'pool-state');
      if (r.weight>0) state.classList.add('in-target');
      const score=node('span',r.score==null?'—':fmt(r.score,3),'pool-score');
      const weight=node('span',r.weight==null?'—':fmt(r.weight*100,0)+'%','pool-weight');
      const held=node('span',r.quantity==null?'—':r.quantity.toLocaleString('zh-CN'),'pool-held');
      const change=node('span',r.change,'pool-change');
      if (r.trade) change.classList.add(r.action);
      const note={draft:'草稿',archived:'已归档'}[r.status] || (r.blocked?'受限':'');
      if (note) change.append(node('small',note));
      btn.append(title,state,score,weight,held,change,node('span','›','pool-arrow'));
      btn.onclick=()=>onSelect(r.id);
      root.append(btn);
    }
  }
  search.oninput=sort.onchange=draw;
  $('pool-filters').onclick=e=>{if(e.target.dataset.scope){scope=e.target.dataset.scope;draw();}};
  $('back-pool').onclick=()=>{
    $('etf-pool').scrollIntoView({block:'start'});
    (root.querySelector('[aria-current=true]')||search).focus({preventScroll:true});
  };
  return (plans,account,id,date)=>{
    $('etf-pool').hidden=!plans.length;
    if(day!==date){day=date;scope='all';search.value='';last='';}
    const next=poolRows(plans,account), key=JSON.stringify([next,id]);
    if(last===key)return;
    const focus=document.activeElement?.dataset.id;
    last=key;rows=next;selected=id;draw();
    if(focus)Array.from(root.children).find(b=>b.dataset.id===focus)?.focus({preventScroll:true});
  };
}
