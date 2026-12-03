// 在专用测试项目的新会话页打开 DevTools Console，粘贴整段，再点「发送」。
(() => {
  const prefix = '[project-chat-loadtest]';
  const liveSelector = '[aria-label="教练正在回复"]';
  const savedSelector = '[aria-label="教练"]';
  const timeoutMs = 60000;
  if (!['http://localhost:13000', 'http://127.0.0.1:13000'].includes(location.origin)
      || !new URLSearchParams(location.search).has('project')
      || !document.querySelector('h1')?.textContent?.startsWith('项目对话压测 ')
      || document.querySelector(`${liveSelector}, ${savedSelector}`)) {
    throw new Error('请打开 probe 创建的压测项目的新会话');
  }

  function visibleText(element) {
    if (!element?.textContent?.trim() || !element.getClientRects().length) return false;
    if (element.checkVisibility?.({ checkOpacity: true, checkVisibilityCSS: true }) === false) return false;
    const rect = element.getBoundingClientRect();
    const scroll = element.closest('[class~="overflow-y-auto"]')?.getBoundingClientRect();
    return rect.bottom > Math.max(0, scroll?.top ?? 0)
      && rect.top < Math.min(innerHeight, scroll?.bottom ?? innerHeight)
      && rect.right > 0 && rect.left < innerWidth;
  }

  function start(event) {
    const button = event.target instanceof Element && event.target.closest('button[aria-label="发送"]');
    const content = button && button.form?.querySelector('textarea[aria-label="项目消息"]')?.value;
    if (!event.isTrusted || !button || button.disabled || !content?.trim().startsWith(prefix)) return;
    document.removeEventListener('click', start, true);
    const started = performance.now();
    const result = { first_visible_ms: null, first_reasoning_summary_ms: null, first_body_ms: null };
    let previous = {};
    let frame;
    const timer = setTimeout(() => finish('timeout'), timeoutMs);
    document.addEventListener('visibilitychange', visibilityChanged);

    function finish(outcome) {
      clearTimeout(timer);
      cancelAnimationFrame(frame);
      document.removeEventListener('visibilitychange', visibilityChanged);
      console.log(JSON.stringify({ record: 'browser_display', outcome, ...result }));
    }

    function visibilityChanged() {
      if (document.hidden) finish('tab_hidden');
    }

    function measure() {
      const live = document.querySelector(liveSelector);
      const saved = document.querySelector(savedSelector);
      const summary = visibleText(live?.querySelector(':scope > details[open] > div'));
      const body = visibleText(live?.querySelector(':scope > div')) || visibleText(saved?.querySelector(':scope > div'));
      const current = { first_visible_ms: summary || body, first_reasoning_summary_ms: summary, first_body_ms: body };
      // 连续两个渲染帧能看到文本，记录点击到前一帧提交后的时间。
      const elapsed = Math.round(performance.now() - started);
      for (const key of Object.keys(current)) {
        if (current[key] && previous[key]) result[key] ??= elapsed;
      }
      if (saved && result.first_body_ms !== null) return finish('completed');
      if (document.querySelector('[role="alert"]')?.textContent?.trim()) return finish('page_error');
      previous = current;
      frame = requestAnimationFrame(measure);
    }

    frame = requestAnimationFrame(measure);
  }

  document.addEventListener('click', start, true);
  console.log('探针已就绪。输入 probe 打印的测试消息，用鼠标点「发送」，保持页面在前台。');
})();
