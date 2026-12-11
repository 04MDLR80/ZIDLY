const dishForm = document.getElementById('dish-credit-form');
const dishQuantities = dishForm.querySelectorAll('[data-dish-points]');
const dishTotal = document.getElementById('dish-credit-total');
const pointFormat = new Intl.NumberFormat('fr-FR');

function showDishTotal() {
  let points = 0;
  for (const input of dishQuantities) {
    if (input.validity.valid) {
      points += (input.valueAsNumber || 0) * Number(input.dataset.dishPoints);
    }
  }
  dishTotal.textContent = pointFormat.format(points) + (points > 1 ? ' points' : ' point');
}

dishForm.addEventListener('input', showDishTotal);
dishForm.addEventListener('formdata', (event) => {
  for (const input of dishQuantities) {
    if (!input.valueAsNumber) event.formData.delete(input.name);
  }
});
showDishTotal();
