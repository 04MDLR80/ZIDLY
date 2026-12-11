/* ZIDLY — Vente par produits : boutons + / −, total indicatif, anti double clic.
   Les montants affichés ici sont indicatifs : le serveur recalcule tout. */
(() => {
  const form = document.getElementById('sale-form');
  if (form) {
    const inputs = [...form.querySelectorAll('input[data-points]')];
    const priceOut = document.getElementById('sale-total-price');
    const pointsOut = document.getElementById('sale-total-points');
    const review = document.getElementById('sale-review-button');
    const quantity = (input) => {
      const n = Number.parseInt(input.value, 10);
      return Number.isFinite(n) && n > 0 ? Math.min(n, 999) : 0;
    };
    const refresh = () => {
      let points = 0, centimes = 0, unknown = false;
      for (const input of inputs) {
        const qty = quantity(input);
        input.closest('.product-card')?.classList.toggle('is-chosen', qty > 0);
        if (!qty) continue;
        points += qty * Number(input.dataset.points);
        if (input.dataset.price === '') unknown = true;
        else centimes += qty * Number(input.dataset.price);
      }
      priceOut.textContent = unknown ? '—' : (centimes / 100).toFixed(2) + ' DH';
      pointsOut.textContent = '+' + points;
      review.disabled = points < 1;
    };
    form.addEventListener('click', (event) => {
      const button = event.target.closest('.qty-btn');
      if (!button) return;
      const input = button.parentElement.querySelector('input');
      input.value = Math.max(0, Math.min(999, quantity(input) + Number(button.dataset.step))) || '';
      refresh();
    });
    form.addEventListener('input', refresh);
    form.addEventListener('formdata', (event) => {
      for (const input of inputs) if (!quantity(input)) event.formData.delete(input.name);
    });
    refresh();
  }
  const confirm = document.getElementById('sale-confirm-form');
  if (confirm) {
    confirm.addEventListener('submit', () => {
      const button = document.getElementById('sale-confirm-button');
      setTimeout(() => { button.disabled = true; button.textContent = 'Enregistrement…'; }, 0);
    });
  }
})();
