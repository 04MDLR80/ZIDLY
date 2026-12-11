/* ZIDLY — Photo de produit : envoyée en base64, comme le logo du commerce. */
document.querySelectorAll('form[data-product-form]').forEach((form) => {
  const file = form.querySelector('[data-image-file]');
  const data = form.querySelector('[data-image-data]');
  if (!file || !data) return;
  file.addEventListener('change', () => { data.value = ''; });
  form.addEventListener('submit', (event) => {
    if (!file.files.length || data.value) return;
    event.preventDefault();
    const photo = file.files[0];
    if (photo.size > 2000000) { alert('Photo : 2 Mo maximum.'); return; }
    const reader = new FileReader();
    reader.onload = () => { data.value = String(reader.result).split(',')[1]; form.requestSubmit(); };
    reader.readAsDataURL(photo);
  });
});
