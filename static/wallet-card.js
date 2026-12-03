export function updateWalletCard(card, name, goal, reward, stamps = 0) {
  card.querySelector('[data-wallet-name]').textContent = name || 'Your business';
  const progress = card.querySelector('[data-wallet-progress]');
  const value = `${stamps} / ${goal}`;
  if (progress.textContent !== value) progress.textContent = value;
  const slots = card.querySelector('[data-wallet-stamps]');
  if (slots.dataset.progress !== value) {
    slots.replaceChildren(...Array.from({ length: goal }, (_, position) => {
      const slot = document.createElement('li');
      if (position < stamps) slot.classList.add('stamped');
      return slot;
    }));
    slots.dataset.progress = value;
  }
  card.querySelector('[data-wallet-reward-text]').textContent = reward;
  card.querySelector('[data-wallet-reward]').hidden = !reward;
}
