/* Shared application navigation. Move existing nodes so handlers and IDs survive. */
(() => {
  'use strict';
  function mount() {
    const nav = document.querySelector('.strategy-nav');
    const header = document.querySelector('.topbar');
    if (!nav || !header) return;
    document.body.classList.add('app-shell');
    const logout = document.getElementById('workspace-logout');
    logout?.addEventListener('click', async () => {
      logout.disabled = true;
      try {
        const session = await fetch('/api/session', {cache: 'no-store'});
        if (session.status !== 401) {
          if (!session.ok) throw new Error();
          const {csrf} = await session.json();
          const response = await fetch('/api/logout', {
            method: 'POST', body: '{}',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
          });
          if (!response.ok || !(await response.json()).ok) throw new Error();
        }
        window.location.replace('/');
      } catch {
        document.getElementById('logout-error').textContent = '退出未完成，请重试。';
        logout.disabled = false;
      }
    });
    const paths = {
      '/workspace': ['工作台', 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z'],
      '/dbp/': ['DBP策略台', 'M4 18c3-6 6-2 8-8s3-6 8-8 M4 21h16'],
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
      if (route === '/dbp/') {
        const label = document.createElement('span');
        label.className = 'nav-group-label';
        label.textContent = '策略';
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
