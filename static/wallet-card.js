export function updateWalletCard(card, name, goal, reward) {
  card.querySelector('[data-wallet-name]').textContent = name || 'Your business';
  card.querySelector('[data-wallet-progress]').textContent = `0 / ${goal}`;
  const strip = card.querySelector('[data-wallet-strip]');
  const source = `${card.dataset.stripUrl}${goal}.png`;
  if (strip.getAttribute('src') !== source) strip.src = source;
  card.querySelector('[data-wallet-reward-text]').textContent = reward;
  card.querySelector('[data-wallet-reward]').hidden = !reward;
}
