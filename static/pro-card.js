import { updateWalletCard } from './wallet-card.js';

const form = document.querySelector('#card-settings');
const card = document.querySelector('[data-wallet-card]');
const name = form.elements.business_name;
const goal = form.elements.stamp_goal;
const reward = form.elements.reward;
const previewState = document.querySelector('#card-preview-state');
const min = Number(goal.min);
const max = Number(goal.max);
const steps = form.querySelectorAll('[data-stamp-step]');
let previewGoal = goal.valueAsNumber;

function refresh() {
  if (goal.validity.valid) previewGoal = goal.valueAsNumber;
  const previewStamps = {
    empty: 0,
    progress: Math.ceil(previewGoal / 2),
    complete: previewGoal,
  };
  updateWalletCard(card, name.value.trim(), previewGoal, reward.value.trim(),
    previewStamps[previewState?.value ?? 'progress']);
  for (const button of steps) {
    const step = Number(button.dataset.stampStep);
    button.disabled = goal.validity.valid && (previewGoal + step < min || previewGoal + step > max);
  }
}

for (const button of steps) {
  button.addEventListener('click', () => {
    const value = Number.isFinite(goal.valueAsNumber) ? goal.valueAsNumber : previewGoal;
    goal.value = Math.min(max, Math.max(min, Math.round(value) + Number(button.dataset.stampStep)));
    refresh();
  });
}

form.addEventListener('input', refresh);
previewState?.addEventListener('change', refresh);
if (!form.querySelector('button[type="submit"]')) form.addEventListener('submit', event => event.preventDefault());
refresh();
