(function () {
  var jobId = document.getElementById('job').dataset.jobId;
  var tbody = document.querySelector('#results tbody');
  var state = { results: [], job: null, summary: null, renderedCount: -1, renderedFinal: false };
  var EXPLAIN = {
    'server-rendered': 'The server already sends the content.',
    'partially server-rendered': 'Part of the content only appears after JavaScript runs.',
    'client-rendered': 'Most of the content only appears after JavaScript runs.'
  };
  var LABELS = { content: 'Content', metadata: 'Metadata', structured_data: 'Structured data', links: 'Links' };

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') { node.textContent = attrs[k]; } else if (k === 'class') { node.className = attrs[k]; } else { node.setAttribute(k, attrs[k]); }
    });
    (children || []).forEach(function (c) { node.append(c); });
    return node;
  }
  function slug(text) { return String(text).replace(/ /g, '-'); }
  function pct(v) { return v === null || v === undefined ? '-' : (Math.round(v * 10) / 10) + '%'; }

  // Detail level: simple or advanced, remembered in this browser.
  function setMode(mode) {
    document.body.classList.toggle('advanced', mode === 'advanced');
    document.querySelectorAll('input[name=mode]').forEach(function (r) { r.checked = r.value === mode; });
    try { localStorage.setItem('ssr-mode', mode); } catch (e) {}
  }
  var saved = 'simple';
  try { saved = localStorage.getItem('ssr-mode') || 'simple'; } catch (e) {}
  setMode(saved);
  document.querySelectorAll('input[name=mode]').forEach(function (r) {
    r.addEventListener('change', function () { setMode(r.value); });
  });

  function problemKind(r) { return r.status === 'ok' ? null : 'problem'; }

  function matches(r) {
    var text = document.getElementById('filter-text').value.trim().toLowerCase();
    var verdict = document.getElementById('filter-verdict').value;
    if (text && r.url.toLowerCase().indexOf(text) === -1) { return false; }
    if (verdict === 'problem') { return r.status !== 'ok'; }
    if (verdict && r.verdict !== verdict) { return false; }
    return true;
  }

  function detailBlock(r) {
    var box = el('div', { class: 'detail-body' });
    if (r.status !== 'ok') {
      if (r.screenshots && r.screenshots.server) { box.append(shots(r)); }
      return box;
    }
    var comp = el('table');
    comp.append(el('thead', {}, [el('tr', {}, ['Component', 'Match', 'Weight', 'Points'].map(function (h) { return el('th', { text: h }); }))]));
    var body = el('tbody');
    Object.keys(LABELS).forEach(function (key) {
      var b = r.breakdown[key];
      body.append(el('tr', {}, [el('td', { text: LABELS[key] }), el('td', { text: pct(b.value) }), el('td', { text: String(b.weight) }), el('td', { text: String(b.points) })]));
    });
    comp.append(body);
    box.append(comp);
    box.append(el('p', { text: 'Without JavaScript: ' + r.server.words + ' words, ' + r.server.dom_nodes + ' DOM nodes, loaded in ' + r.server.load_ms + ' ms. With JavaScript: ' + r.client.words + ' words, ' + r.client.dom_nodes + ' DOM nodes, settled after ' + r.client.load_ms + ' ms.' }));
    box.append(el('p', { text: 'Title without JavaScript: "' + r.server.title + '". With JavaScript: "' + r.client.title + '".' }));
    if (r.missing_words.length) { box.append(el('p', { text: 'Words only present after JavaScript: ' + r.missing_words.join(', ') })); }
    if (r.warnings.length) {
      var ul = el('ul');
      r.warnings.forEach(function (w) { ul.append(el('li', { text: w })); });
      box.append(el('strong', { text: 'Findings' }), ul);
    }
    box.append(shots(r));
    return box;
  }

  function shots(r) {
    var wrap = el('div', { class: 'shots' });
    [['server', 'Without JavaScript'], ['client', 'With JavaScript'], ['diff', 'Differences in red']].forEach(function (pair) {
      var name = r.screenshots && r.screenshots[pair[0]];
      if (!name) { return; }
      var href = '/jobs/' + jobId + '/shots/' + name;
      wrap.append(el('figure', {}, [
        el('a', { href: href, target: '_blank', rel: 'noopener' }, [el('img', { src: href, alt: pair[1] + ' screenshot of ' + r.url, loading: 'lazy' })]),
        el('figcaption', { text: pair[1] })]));
    });
    return wrap;
  }

  function render() {
    tbody.textContent = '';
    var shown = 0;
    state.results.forEach(function (r) {
      if (!matches(r)) { return; }
      shown++;
      var ok = r.status === 'ok';
      var verdictText = ok ? r.verdict : (r.status === 'http_error' ? 'HTTP ' + r.http_status : 'could not load');
      var urlCell = el('td', { class: 'url' }, [el('a', { href: r.url, rel: 'noopener noreferrer', target: '_blank', text: r.url })]);
      urlCell.append(el('p', { class: 'explain', text: ok ? (EXPLAIN[r.verdict] || '') : (r.error || '') }));
      var cells = [
        urlCell,
        el('td', {}, [el('span', { class: 'badge ' + (ok ? slug(r.verdict) : 'problem'), text: verdictText })]),
        el('td', { class: 'num', text: ok ? String(r.score) : '-' }),
        el('td', { class: 'adv num', text: ok ? pct(r.content_match) : '-' }),
        el('td', { class: 'adv num', text: ok ? pct(r.metadata_match) : '-' }),
        el('td', { class: 'adv num', text: ok ? pct(r.structured_data_match) : '-' }),
        el('td', { class: 'adv num', text: ok ? pct(r.link_match) : '-' })
      ];
      tbody.append(el('tr', {}, cells));
      var detail = detailBlock(r);
      if (detail.childNodes.length) {
        var td = el('td', { colspan: '7' }, [detail]);
        tbody.append(el('tr', { class: 'detail' }, [td]));
      }
    });
    document.getElementById('no-matches').hidden = shown > 0 || state.results.length === 0;
  }

  function summary(s) {
    var box = document.getElementById('summary');
    box.textContent = '';
    function tile(label, value) { box.append(el('div', {}, [el('strong', { text: String(value) }), el('span', { class: 'muted', text: label })])); }
    tile('URLs analysed', s.analyzed);
    tile('Average score', s.average_score === null ? '-' : s.average_score);
    ['server-rendered', 'partially server-rendered', 'client-rendered'].forEach(function (v) { tile(v.charAt(0).toUpperCase() + v.slice(1), s.verdicts[v] || 0); });
    if (s.http_errors + s.failed) { tile('Not scored', s.http_errors + s.failed); }
  }

  function update(data) {
    var job = data.job;
    state.job = job; state.results = data.results;
    var badge = document.getElementById('job-status');
    badge.textContent = job.status;
    badge.className = 'badge ' + job.status;
    document.getElementById('job-title').textContent = job.total === 1 ? 'Analysis of 1 URL' : 'Analysis of ' + job.total + ' URLs';
    var progress = document.getElementById('progress');
    progress.max = job.total; progress.value = job.done;
    var text = job.done + ' of ' + job.total + ' done';
    if (job.current && job.current.length && !job.finished) { text += ' - analysing ' + job.current[0]; }
    document.getElementById('progress-text').textContent = text;
    var err = document.getElementById('job-error');
    err.hidden = !job.error; err.textContent = job.error || '';
    document.getElementById('cancel').hidden = job.finished;
    if (data.results.length) {
      document.getElementById('results-card').hidden = false;
      summary(data.summary);
      if (state.renderedCount !== data.results.length || state.renderedFinal !== job.finished) {
        state.renderedCount = data.results.length; state.renderedFinal = job.finished;
        render();
      }
    }
    return job.finished;
  }

  function poll() {
    fetch('/api/jobs/' + jobId + '/results')
      .then(function (r) { return r.json(); })
      .then(function (data) { if (!update(data)) { setTimeout(poll, 1500); } })
      .catch(function () { setTimeout(poll, 3000); });
  }

  document.getElementById('filter-text').addEventListener('input', render);
  document.getElementById('filter-verdict').addEventListener('change', render);
  document.getElementById('cancel').addEventListener('click', function () {
    this.disabled = true;
    fetch('/api/jobs/' + jobId + '/cancel', { method: 'POST' });
  });
  poll();
})();
