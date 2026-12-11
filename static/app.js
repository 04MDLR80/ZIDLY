(()=>{const button=document.getElementById('mobile-menu-toggle');const overlay=document.getElementById('sidebar-screen');const sidebar=document.getElementById('app-sidebar');const close=()=>{document.body.classList.remove('sidebar-open');if(button)button.setAttribute('aria-expanded','false')};if(button){button.addEventListener('click',()=>{const on=!document.body.classList.contains('sidebar-open');document.body.classList.toggle('sidebar-open',on);button.setAttribute('aria-expanded',on?'true':'false')})}if(overlay)overlay.addEventListener('click',close);if(sidebar)sidebar.querySelectorAll('a').forEach(link=>link.addEventListener('click',close));document.addEventListener('keydown',ev=>{if(ev.key==='Escape')close()});})();
;(()=>{const btn=document.getElementById('copy-recovery');if(!btn)return;btn.addEventListener('click',async()=>{try{await navigator.clipboard.writeText(btn.dataset.value);btn.textContent='Code copié ✓';}catch(e){btn.textContent='Sélectionnez le code ci-dessus pour le copier';}})})();
// Formulaires de points : confirmation éventuelle (data-confirm), puis un seul envoi (data-once).
// Le serveur refuse déjà les doublons ; ceci évite au caissier de cliquer deux fois.
;(()=>{
  const release=form=>{delete form.dataset.sent;form.querySelectorAll('button').forEach(b=>{b.disabled=false;b.removeAttribute('aria-busy')})};
  document.addEventListener('submit',ev=>{
    const form=ev.target;
    if(!(form instanceof HTMLFormElement))return;
    if(form.dataset.confirm&&!window.confirm(form.dataset.confirm)){ev.preventDefault();return}
    if(!form.hasAttribute('data-once'))return;
    if(form.dataset.sent){ev.preventDefault();return}
    form.dataset.sent='1';
    // Désactivé juste après l'envoi, pour que le bouton cliqué soit encore transmis.
    setTimeout(()=>form.querySelectorAll('button').forEach(b=>{b.disabled=true;b.setAttribute('aria-busy','true')}),0);
  });
  // Retour arrière depuis la page suivante : le formulaire redevient utilisable.
  window.addEventListener('pageshow',ev=>{if(ev.persisted)document.querySelectorAll('form[data-sent]').forEach(release)});
})();
