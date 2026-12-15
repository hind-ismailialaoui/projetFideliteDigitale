import { createQrScanner, postQr } from './qr-scanner.js';

const dialog = document.querySelector('#stamp-dialog');
const title = document.querySelector('#stamp-dialog-title');
const resultPanel = dialog.querySelector('.pro-stamp-result');
const resultText = resultPanel.querySelector('[data-stamp-result]');
const pendingScans = new Map();

const camera = createQrScanner(dialog, async qr => {
  // If the server saved a stamp before the connection dropped, reuse the scan ID.
  if (!pendingScans.has(qr)) pendingScans.set(qr, crypto.randomUUID().replaceAll('-', ''));
  const scanId = pendingScans.get(qr);
  const result = await postQr(dialog, qr, { scan_id: scanId });
  if (pendingScans.get(qr) === scanId) pendingScans.delete(qr);
  return result;
}, result => {
  camera.stop();
  camera.scanner.hidden = true;
  resultPanel.hidden = false;
  if (result.kind === 'reward') {
    title.textContent = result.redeemed ? 'Reward recorded' : 'Reward already recorded';
    resultText.textContent = `${result.card_name} · ${result.reward || 'Loyalty reward'}`;
    title.focus();
    return;
  }
  if (result.added) {
    title.textContent = 'Stamp added';
  } else {
    title.textContent = result.stamps === result.stamp_goal ? 'Card complete' : 'Scan already recorded';
  }
  const progress = `${result.card_name} · ${result.stamps} / ${result.stamp_goal} stamps`;
  resultText.textContent = result.added && result.stamps === result.stamp_goal
    ? `${progress}. Card complete.` : progress;
  title.focus();
});

function scanCustomer() {
  resultPanel.hidden = true;
  title.textContent = 'Scan a card or reward';
  if (!dialog.open) dialog.showModal();
  title.focus();
  camera.start();
}

document.querySelector('#scan-customer').addEventListener('click', scanCustomer);
dialog.querySelector('[data-scan-next]').addEventListener('click', scanCustomer);
