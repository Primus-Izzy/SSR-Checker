(function () {
  var form = document.getElementById('analyse-form');
  var errorBox = document.getElementById('form-error');
  var button = document.getElementById('submit');
  // Job ids are the key to their results, so the server does not list jobs. This browser
  // remembers the ones it started.
  var RECENT_KEY = 'ssr-recent-jobs';
  var JOB_ID = /^[A-Za-z0-9-]{1,64}$/;

  function showError(message) { errorBox.textContent = message; errorBox.hidden = false; }

  function loadRecent() {
    try {
      var list = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]');
      return Array.isArray(list) ? list.filter(function (job) { return job && JOB_ID.test(job.id); }) : [];
    } catch (e) { return []; }
  }
  function saveRecent(list) {
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, 8))); } catch (e) {}
  }

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    errorBox.hidden = true;
    var data = new FormData(form);
    var file = data.get('file');
    var hasFile = file && file.name;
    if (!hasFile && !String(data.get('urls') || '').trim()) {
      showError('Enter at least one URL or choose a file.');
      return;
    }
    button.disabled = true;
    button.textContent = 'Starting...';
    fetch('/api/jobs', { method: 'POST', body: data })
      .then(function (response) { return response.json().then(function (body) { return { ok: response.ok, body: body }; }); })
      .then(function (r) {
        if (!r.ok) { throw new Error(r.body.error || 'The analysis could not be started.'); }
        var recent = loadRecent().filter(function (job) { return job.id !== r.body.id; });
        recent.unshift({ id: r.body.id, created_at: r.body.created_at, total: r.body.total });
        saveRecent(recent);
        window.location.href = '/jobs/' + encodeURIComponent(r.body.id);
      })
      .catch(function (err) {
        showError(err.message);
        button.disabled = false;
        button.textContent = 'Analyse';
      });
  });

  var recent = loadRecent();
  if (!recent.length) { return; }
  var list = document.getElementById('recent-list');
  recent.forEach(function (job) {
    var li = document.createElement('li');
    var link = document.createElement('a');
    link.href = '/jobs/' + encodeURIComponent(job.id);
    var total = Number(job.total) || 0;
    link.textContent = String(job.created_at || '').replace('T', ' ').replace('+00:00', ' UTC') + ' - ' + total + (total === 1 ? ' URL' : ' URLs');
    var badge = document.createElement('span');
    badge.className = 'badge';
    badge.textContent = '...';
    li.append(link, ' ', badge);
    list.appendChild(li);
    fetch('/api/jobs/' + encodeURIComponent(job.id))
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data) {  // deleted by the clean-up: forget it
          li.remove();
          saveRecent(loadRecent().filter(function (j) { return j.id !== job.id; }));
          if (!list.children.length) { document.getElementById('recent').hidden = true; }
          return;
        }
        badge.textContent = data.status;
        badge.className = 'badge ' + data.status;
      })
      .catch(function () {});
  });
  document.getElementById('recent').hidden = false;
})();
