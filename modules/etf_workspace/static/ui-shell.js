/* Shared application navigation. Move existing nodes so handlers and IDs survive. */
(() => {
  'use strict';
  function mount() {
    const nav = document.querySelector('.strategy-nav');
    const header = document.querySelector('.topbar');
    if (!nav || !header) return;
    document.body.classList.add('app-shell');
    const paths = {
      '/workspace': ['工作台', 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z'],
      '/etf': ['ETF交易台', 'M4 20V10 M10 20V4 M16 20v-7 M22 20H2'],
      '/overnight': ['尾盘选股', 'M3 4h18l-7 8v7l-4 2v-9z'],
      '/dbp/': ['DBP策略台', 'M4 18c3-6 6-2 8-8s3-6 8-8 M4 21h16'],
      '/stocks': ['股票数据', 'M3 6c0-4 18-4 18 0s-18 4-18 0 M3 6v12c0 4 18 4 18 0V6 M3 12c0 4 18 4 18 0']
    };
    const sidebar = document.createElement('aside');
    sidebar.className = 'app-sidebar';
    sidebar.setAttribute('aria-label', '工作台导航');
    const brand = header.querySelector('.brand');
    if (brand) sidebar.append(brand);
    const links = document.createElement('nav');
    links.className = 'app-navigation';
    links.setAttribute('aria-label', '策略导航');
    nav.querySelectorAll('.strategy-nav-link').forEach(link => {
      const route = link.getAttribute('href');
      if (route === '/etf' || route === '/stocks') {
        const label = document.createElement('span');
        label.className = 'nav-group-label';
        label.textContent = route === '/etf' ? '策略' : '数据';
        links.append(label);
      }
      const [name, path] = paths[route] || [link.textContent, 'M4 4h16v16H4z'];
      link.textContent = '';
      link.title = name;
      const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
      icon.setAttribute('viewBox', '0 0 24 24');
      icon.setAttribute('aria-hidden', 'true');
      const drawing = document.createElementNS('http://www.w3.org/2000/svg', 'path');
      drawing.setAttribute('d', path);
      icon.append(drawing);
      const text = document.createElement('span');
      text.textContent = name;
      link.append(icon, text);
      links.append(link);
    });
    sidebar.append(links);
    const foot = document.createElement('div');
    foot.className = 'sidebar-foot';
    foot.innerHTML = '<span class="workspace-avatar" aria-hidden="true">A</span><span><strong>私人工作空间</strong><small>研究 · 记录 · 复盘</small></span>';
    sidebar.append(foot);
    nav.replaceWith(sidebar);
    const crumb = document.createElement('div');
    crumb.className = 'app-breadcrumb';
    crumb.innerHTML = '<span>工作空间</span><span aria-hidden="true">/</span>';
    const current = document.createElement('strong');
    current.textContent = (paths[location.pathname] || ['策略工作台'])[0];
    crumb.append(current);
    header.prepend(crumb);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
  else mount();
})();
