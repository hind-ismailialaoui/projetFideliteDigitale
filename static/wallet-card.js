function placeStamp(slot, seed, position) {
  // A card and slot always get the same variation, including after a refresh.
  let hash = 2166136261;
  for (const character of `${seed}:${position}`) {
    hash = Math.imul(hash ^ character.charCodeAt(0), 16777619);
  }
  hash = Math.imul(hash ^ (hash >>> 16), 0x45d9f3b) >>> 0;
  slot.style.setProperty('--stamp-x', `${hash % 13 - 6}%`);
  slot.style.setProperty('--stamp-y', `${(hash >>> 8) % 13 - 6}%`);
  slot.style.setProperty('--stamp-angle', `${(hash >>> 16) % 29 - 14}deg`);
}

export function updateWalletCard(card, name, goal, reward, stamps = 0, stampSeed = 'preview', appearance = {}) {
  card.querySelector('[data-wallet-name]').textContent = name || 'Your business';
  const progress = card.querySelector('[data-wallet-progress]');
  const value = `${stamps} / ${goal}`;
  if (progress.textContent !== value) progress.textContent = value;
  const slots = card.querySelector('[data-wallet-stamps]');
  if (slots.dataset.progress !== value || slots.dataset.stampSeed !== stampSeed) {
    slots.replaceChildren(...Array.from({ length: goal }, (_, position) => {
      const slot = document.createElement('li');
      if (position < stamps) {
        slot.classList.add('stamped');
        placeStamp(slot, stampSeed, position);
      }
      return slot;
    }));
    slots.dataset.progress = value;
    slots.dataset.stampSeed = stampSeed;
  }
  card.querySelector('[data-wallet-reward-text]').textContent = reward;
  card.querySelector('[data-wallet-reward]').hidden = !reward;
  card.style.setProperty('--card-background', appearance.background || '');
  card.style.setProperty('--card-foreground', appearance.foreground || '');
  card.style.setProperty('--card-stamp-color', appearance.stamp_color || '');
  card.style.setProperty('--card-stamp-background', appearance.stamp_background || '');
  for (const kind of ['logo', 'banner']) {
    const image = card.querySelector(`[data-wallet-${kind}]`);
    if (!image) continue;
    const source = appearance[kind] || image.dataset.walletFallback;
    if (source && image.getAttribute('src') !== source) image.src = source;
    if (!source) image.removeAttribute('src');
    image.hidden = !source;
  }
}
