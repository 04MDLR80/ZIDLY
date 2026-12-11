/* ZIDLY — Carte client : solde mis à jour et confirmation visuelle après un achat.
   Interroge le serveur toutes les 5 s, seulement quand la page est affichée. */
(() => {
  const banner = document.getElementById('card-live');
  const balance = document.getElementById('card-points');
  if (!banner || !balance || !window.fetch) return;
  let last = Number(banner.dataset.last) || 0;
  let points = Number(banner.dataset.points) || 0;
  let timer = null, failures = 0;
  async function check() {
    if (document.visibilityState !== 'visible') return;
    try {
      const response = await fetch(banner.dataset.url, { headers: { Accept: 'application/json' }, cache: 'no-store', credentials: 'same-origin' });
      if (!response.ok) throw new Error(String(response.status));
      const data = await response.json();
      failures = 0;
      if (data.last_id !== last && data.last_kind === 'earn' && data.last_points > 0) {
        banner.textContent = '✓ +' + data.last_points + ' points chez ' + data.business + ' · nouveau solde ' + data.points + ' points';
        banner.hidden = false;
        banner.classList.remove('is-visible'); void banner.offsetWidth; banner.classList.add('is-visible');
        try { navigator.vibrate?.(80); } catch (_) {}
      }
      if (data.points !== points) balance.textContent = data.points;
      last = data.last_id; points = data.points;
    } catch (_) {
      failures += 1;
      if (failures >= 6) stop();   // session expirée ou serveur indisponible : on arrête
    }
  }
  function start() { if (!timer) timer = setInterval(check, 5000); }
  function stop() { clearInterval(timer); timer = null; }
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') { check(); start(); } });
  start();
})();
