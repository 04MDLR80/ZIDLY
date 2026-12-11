/* ZIDLY — Lecture QR locale, sans dépendance à BarcodeDetector. */
(() => {
  const form = document.getElementById('cashier-scan-form');
  if (!form) return;
  const input = document.getElementById('scan-raw-code');
  const start = document.getElementById('start-qr-camera');
  const stop = document.getElementById('stop-qr-camera');
  const area = document.getElementById('camera-scanner');
  const status = document.getElementById('scan-camera-status');
  const file = document.getElementById('zidly-qr-file');
  const select = document.getElementById('zidly-camera-choice');
  const reader = document.getElementById('zidly-qr-reader');
  let qr = null, busy = false, running = false, accepted = false;
  const message = text => { area.hidden = false; status.textContent = text; };
  function controls() {
    start.disabled = busy || running;
    stop.disabled = busy;
    file.disabled = busy || running;
    select.disabled = busy || running;
  }
  function engine() {
    if (!window.Html5Qrcode) throw new Error('Bibliothèque QR indisponible. Réinstallez le correctif.');
    if (!qr) qr = new Html5Qrcode('zidly-qr-reader', {
      formatsToSupport: [Html5QrcodeSupportedFormats.QR_CODE],
      useBarCodeDetectorIfSupported: false, verbose: false
    });
    return qr;
  }
  async function close(hide = true) {
    if (running && qr) { await qr.stop(); running = false; }
    if (qr) { qr.clear(); qr = null; }
    if (hide) area.hidden = true;
    controls();
  }
  function valid(text) {
    const code = String(text || '').trim().toUpperCase();
    return /^ZDL-[A-Z0-9-]{8,48}$/.test(code) ? code : null;
  }
  async function identify(code) {
    if (accepted) return;
    accepted = true; busy = true; controls();
    // Retour visible et tactile : cadre vert et courte vibration (si le téléphone le permet).
    area.classList.add('is-recognised');
    try { navigator.vibrate?.(120); } catch (_) {}
    message('Carte reconnue. Identification…');
    try { await close(false); }
    catch (err) { console.warn('ZIDLY : fermeture caméra', err); }
    input.value = code;
    form.requestSubmit();
  }
  function explain(err) {
    const detail = String(err?.message || err || 'Erreur inconnue');
    if (/NotAllowed|Permission|denied/i.test(detail)) return 'Autorisez la caméra dans les paramètres du navigateur et de Windows.';
    if (/NotFound|DevicesNotFound/i.test(detail)) return 'Aucune caméra disponible. Vérifiez votre webcam.';
    if (/NotReadable|TrackStart/i.test(detail)) return 'Caméra occupée ou inaccessible. Fermez les autres applications vidéo.';
    return 'Impossible de lire le QR : ' + detail;
  }
  start.addEventListener('click', async () => {
    if (busy || running || accepted) return;
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      message('Caméra bloquée : utilisez localhost sur le PC ou HTTPS sur le téléphone. Vous pouvez aussi importer une image QR.'); return;
    }
    busy = true; controls(); message('Ouverture de la caméra…');
    let pending = null;
    try {
      const scanner = engine();
      const camera = select.value || { facingMode: 'environment' };
      await scanner.start(camera, { fps: 10, qrbox: (w,h) => { const n = Math.floor(Math.min(w,h)*0.8); return {width:n,height:n}; } }, text => {
        if (accepted) return;
        const code = valid(text);
        if (!code) { message('QR détecté, mais ce n’est pas une carte personnelle ZIDLY.'); return; }
        if (!running) { pending = code; return; }
        void identify(code);
      }, () => {});
      running = true; busy = false; controls();
      if (pending) { await identify(pending); return; }
      message('Présentez le QR personnel du client.');
      try {
        const cameras = await navigator.mediaDevices.enumerateDevices();
        const chosen = select.value;
        select.replaceChildren(new Option('Caméra automatique', ''));
        cameras.filter(c => c.kind === 'videoinput').forEach((c,i) => select.add(new Option(c.label || 'Caméra '+(i+1), c.deviceId)));
        select.value = chosen; controls();
      } catch (_) {}
    } catch (err) {
      busy = false; try { await close(false); } catch (_) {} controls(); message(explain(err));
    }
  });
  stop.addEventListener('click', async () => {
    if (busy) return;
    busy = true; controls();
    try { await close(); } catch (err) { message(explain(err)); }
    finally { busy = false; controls(); }
  });
  file.addEventListener('change', async () => {
    const image = file.files?.[0]; file.value = '';
    if (!image || busy || running || accepted) return;
    busy = true; controls(); message('Lecture de l’image…');
    try {
      const text = await engine().scanFile(image, false);
      const code = valid(text);
      if (!code) throw new Error('Ce QR ne correspond pas à une carte personnelle ZIDLY.');
      await identify(code);
    } catch (err) {
      try { await close(false); } catch (_) {} message(explain(err));
    } finally { if (!accepted) { busy = false; controls(); } }
  });
  window.addEventListener('pagehide', () => {
    reader.querySelectorAll('video').forEach(v => v.srcObject?.getTracks?.().forEach(t => t.stop()));
  });
})();
