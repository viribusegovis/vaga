/* Vaga UI: shared helpers. Included inline by base.html. Plain ES2017, no deps. */
(function () {
  'use strict';
  var V = window.Vaga = {};

  /* ---------------------------------------------------------------- toasts */
  var shelf = document.getElementById('toasts');

  // toast(text, {kind: 'ok'|'err'|'', action: 'Undo', onAction: fn, ms})
  V.toast = function (text, opts) {
    opts = opts || {};
    var t = document.createElement('div');
    t.className = 'toast ' + (opts.kind || '');
    t.setAttribute('role', opts.kind === 'err' ? 'alert' : 'status');
    var m = document.createElement('div');
    m.className = 'msg';
    m.textContent = text;
    t.appendChild(m);
    if (opts.action) {
      var a = document.createElement('button');
      a.className = 'btn sm';
      a.textContent = opts.action;
      a.addEventListener('click', function () { close(); opts.onAction(); });
      t.appendChild(a);
    }
    var x = document.createElement('button');
    x.className = 'btn sm quiet';
    x.setAttribute('aria-label', 'Dismiss');
    x.textContent = '×';
    x.addEventListener('click', close);
    t.appendChild(x);
    shelf.appendChild(t);
    while (shelf.children.length > 4) shelf.removeChild(shelf.firstChild);
    var timer = setTimeout(close, opts.ms || (opts.kind === 'err' ? 9000 : 4500));
    function close() { clearTimeout(timer); if (t.parentNode) t.parentNode.removeChild(t); }
    return close;
  };

  /* ------------------------------------------------------------------ posts */
  // Post form data to an existing route. The server answers a script's post
  // with {redirect} instead of redirecting (see serve.redirects_as_json); the
  // message the page would have shown rides on that URL as msg/kind.
  // Posts go one at a time. Each route loads jobs.json, changes one job and
  // saves it whole, so two overlapping posts (i on one row, a on the next)
  // would each save over the other's change.
  var queue = Promise.resolve();
  V.post = function (action, data) {
    var turn = queue.then(function () { return send(action, data); });
    queue = turn.catch(function () {});
    return turn;
  };
  async function send(action, data) {
    var res = await fetch(action, {
      method: 'POST', body: data, headers: { 'X-Vaga': 'fetch' }
    });
    if (!res.ok) {
      var detail = '';
      try { detail = (await res.json()).error || ''; } catch (e) { /* not JSON */ }
      throw new Error('HTTP ' + res.status + (detail ? ': ' + detail : ''));
    }
    var out = await res.json();
    var u = new URL(out.redirect || '/', location.origin);
    return { redirect: u, msg: u.searchParams.get('msg'),
             kind: u.searchParams.get('kind') || 'ok' };
  }

  V.form = function (pairs) {
    var f = new FormData();
    Object.keys(pairs).forEach(function (k) { f.append(k, pairs[k]); });
    return f;
  };

  // Forms marked data-ajax post in place and report through a toast.
  // data-ajax="reload" reloads afterwards, for forms whose result changes the
  // page's structure (rows added or dropped).
  document.addEventListener('submit', async function (e) {
    var form = e.target;
    if (!form.matches('form[data-ajax]') || e.defaultPrevented) return;
    e.preventDefault();
    var btn = e.submitter;
    var action = (btn && btn.getAttribute('formaction')) || form.getAttribute('action');
    var label = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = btn.dataset.busy || 'Saving…'; }
    try {
      var r = await V.post(action, new FormData(form));
      if (form.dataset.ajax === 'reload' && r.kind !== 'err') {
        sessionStorage.setItem('vaga-flash', JSON.stringify([r.msg || form.dataset.ok || 'Saved.', r.kind]));
        location.reload();
        return;
      }
      // The routes' generic "Saved." says less than the form's own message.
      var said = (!r.msg || r.msg === 'Saved.') && form.dataset.ok ? form.dataset.ok : (r.msg || 'Saved.');
      V.toast(said, { kind: r.kind });
      form.dispatchEvent(new CustomEvent('saved', { detail: r, bubbles: true }));
      if (form.hasAttribute('data-poll')) V.kick();
    } catch (err) {
      V.toast('Could not save: ' + err.message, { kind: 'err' });
    }
    if (btn) { btn.disabled = false; btn.textContent = label; }
  });

  // A message handed over by the server (?msg=) or by a reload above becomes
  // a toast, and leaves the address bar so a refresh doesn't repeat it.
  (function () {
    var held = sessionStorage.getItem('vaga-flash');
    if (held) {
      sessionStorage.removeItem('vaga-flash');
      var h = JSON.parse(held);
      V.toast(h[0], { kind: h[1] });
    }
    var q = new URLSearchParams(location.search);
    if (q.has('msg')) {
      V.toast(q.get('msg'), { kind: q.get('kind') || 'ok' });
      q.delete('msg'); q.delete('kind');
      var rest = q.toString();
      history.replaceState(null, '', location.pathname + (rest ? '?' + rest : '') + location.hash);
    }
  })();

  /* ------------------------------------------------------------ top bar live */
  var page = document.body.dataset;
  var seq = +page.seq;
  var passes = +page.passes;
  var running = page.run === 'running';
  var reading = page.reading === 'running';
  var el = function (id) { return document.getElementById(id); };

  function shortStep(s) { return (s || '').replace(/^\s+/, ''); }
  function readCount(line) {
    var m = /\[(\d+)\/(\d+)\]/.exec(line || '');
    return m ? m[1] + '/' + m[2] : '';
  }

  function paint(s) {
    el('live-run').hidden = s.state !== 'running';
    el('live-run-step').textContent = shortStep(s.step) || 'starting…';
    el('live-read').hidden = s.reading !== 'running';
    el('live-read-n').textContent = readCount(s.read_step);
    document.querySelectorAll('[data-while-idle]').forEach(function (b) {
      b.disabled = s.state === 'running';
    });
    var fetchBtn = el('fetch-new');
    if (fetchBtn) fetchBtn.innerHTML = s.state === 'running'
      ? '<span class="spin"></span>Fetching' : 'Fetch new';
    var news = s.seq !== seq;
    var reread = s.read_passes !== passes && s.reading !== 'running';
    el('live-fresh').hidden = !(news || reread);
    el('live-fresh').textContent = news ? 'New results · refresh' : 'Scores updated · refresh';
  }

  var pollTimer;
  V.poll = function () {
    clearTimeout(pollTimer);
    fetch('/status').then(function (r) { return r.json(); }).then(function (s) {
      if (running && s.state !== 'running') {
        V.toast(page.run === 'running' || V.started ? 'Fetch finished.' : 'Run finished.',
                { kind: 'ok', action: 'Refresh', onAction: function () { location.reload(); } });
      }
      running = s.state === 'running';
      reading = s.reading === 'running';
      paint(s);
      if (kicks > 0) kicks--;
      pollTimer = setTimeout(V.poll, running || reading || kicks > 0 ? 1500 : 15000);
    }).catch(function () { pollTimer = setTimeout(V.poll, 30000); });
  };
  // After starting something, poll fast for a while: the worker thread may not
  // have marked itself running yet when the first answer comes back.
  var kicks = 0;
  V.kick = function () { kicks = 6; V.poll(); };
  el('live-fresh').addEventListener('click', function () { location.reload(); });

  // Fetch buttons start a run without leaving the page.
  document.querySelectorAll('form[data-run]').forEach(function (f) {
    f.addEventListener('submit', async function (e) {
      e.preventDefault();
      try {
        await V.post(f.getAttribute('action'), new FormData(f));
        V.started = true;
        V.toast(f.dataset.run + ' started. Results arrive in the background.');
        V.kick();
      } catch (err) {
        V.toast('Could not start: ' + err.message, { kind: 'err' });
      }
    });
  });
  V.poll();

  /* ------------------------------------------------------------------ quit */
  el('quit').addEventListener('click', async function () {
    var b = this;
    b.disabled = true; b.textContent = 'Stopping…';
    var stopped = '<p style="font:14px/1.6 system-ui;color:#9aadc1;text-align:center;' +
                  'padding:80px 20px">Vaga has stopped. Close this tab.<br>' +
                  'Start it again with <b>Vaga.cmd</b>.</p>';
    try {
      var r = await fetch('/shutdown', { method: 'POST' });
      if (r.status === 409) {
        var e = await r.json();
        b.disabled = false; b.textContent = 'Quit';
        V.toast(e.error, { kind: 'err' });
        return;
      }
      document.body.innerHTML = stopped;
    } catch (err) {
      // The server dying mid-request is the expected success path here.
      document.body.innerHTML = stopped;
    }
  });

  /* -------------------------------------------------------- keyboard help */
  V.typing = function (e) {
    var t = e.target;
    return t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName);
  };
  document.addEventListener('keydown', function (e) {
    if (e.key === '?' && !V.typing(e) && !e.ctrlKey && !e.metaKey) {
      var d = el('keys');
      if (d) { e.preventDefault(); d.open ? d.close() : d.showModal(); }
    }
  });

  /* ---------------------------------------------------------- tiny markdown */
  // Enough for the assistant's replies: fences, inline code, bold, italics,
  // headings, lists, paragraphs. Escapes first, so model output can't inject.
  function esc(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }
  function inline(s) {
    return s
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/(^|[\s(])\*([^*\s][^*]*)\*(?=[\s).,;:!?]|$)/g, '$1<em>$2</em>');
  }
  V.markdown = function (src) {
    var out = [], para = [], list = null;
    var parts = src.split(/^```[^\n]*\n?/m);
    function flushPara() { if (para.length) { out.push('<p>' + inline(para.join('<br>')) + '</p>'); para = []; } }
    function flushList() { if (list) { out.push('<' + list.tag + '>' + list.items.map(function (i) {
      return '<li>' + inline(i) + '</li>'; }).join('') + '</' + list.tag + '>'); list = null; } }
    parts.forEach(function (part, n) {
      if (n % 2 === 1) {             // inside a fence
        flushPara(); flushList();
        out.push('<pre><code>' + esc(part.replace(/\n$/, '')) + '</code></pre>');
        return;
      }
      esc(part).split('\n').forEach(function (line) {
        var m;
        if (!line.trim()) { flushPara(); flushList(); return; }
        if ((m = /^#{1,6}\s+(.*)$/.exec(line))) { flushPara(); flushList(); out.push('<h4>' + inline(m[1]) + '</h4>'); return; }
        if ((m = /^\s*[-*•]\s+(.*)$/.exec(line))) { flushPara();
          if (!list || list.tag !== 'ul') { flushList(); list = { tag: 'ul', items: [] }; }
          list.items.push(m[1]); return; }
        if ((m = /^\s*\d+[.)]\s+(.*)$/.exec(line))) { flushPara();
          if (!list || list.tag !== 'ol') { flushList(); list = { tag: 'ol', items: [] }; }
          list.items.push(m[1]); return; }
        flushList(); para.push(line);
      });
      flushPara(); flushList();
    });
    return out.join('');
  };
})();
