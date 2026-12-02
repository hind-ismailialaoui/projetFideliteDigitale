import { updateWalletCard } from './wallet-card.js';

(() => {
  const dialog = document.querySelector('#loyalty-dialog');
  const title = document.querySelector('#loyalty-dialog-title');
  const scanner = document.querySelector('#loyalty-scanner');
  const confirmation = document.querySelector('#loyalty-confirmation');
  const video = document.querySelector('#loyalty-video');
  const status = document.querySelector('#loyalty-scan-status');
  const retry = document.querySelector('#loyalty-retry');
  const photo = document.querySelector('#loyalty-photo');
  const list = document.querySelector('#loyalty-list');
  const empty = document.querySelector('#loyalty-empty');
  const rowTemplate = document.querySelector('#loyalty-card-row-template');
  const wallet = document.querySelector('#loyalty-wallet-link');
  const walletActions = document.querySelector('#loyalty-wallet-actions');
  const csrf = document.querySelector('#loyalty-csrf').value;
  const canvas = document.createElement('canvas');
  const context = canvas.getContext('2d', { willReadFrequently: true });
  const cards = new Map(Array.from(list.querySelectorAll('[data-card-id]'), row => [row.dataset.cardId, row]));

  let stream;
  let timer;
  let operation = 0;

  function stopCamera() {
    window.clearTimeout(timer);
    stream?.getTracks().forEach(track => track.stop());
    stream = null;
    video.srcObject = null;
  }

  function startOperation() {
    stopCamera();
    retry.hidden = true;
    return ++operation;
  }

  function active(current) {
    return dialog.open && current === operation;
  }

  function decode(source, width, height) {
    const scale = Math.min(1, 960 / Math.max(width, height));
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    context.drawImage(source, 0, 0, canvas.width, canvas.height);
    const pixels = context.getImageData(0, 0, canvas.width, canvas.height);
    const result = window.jsQR(pixels.data, pixels.width, pixels.height);
    return result?.data;
  }

  function scanError(message) {
    stopCamera();
    status.textContent = message;
    retry.hidden = !navigator.mediaDevices?.getUserMedia;
  }

  function showCard(card, heading) {
    scanner.hidden = true;
    confirmation.hidden = false;
    title.textContent = heading;
    updateWalletCard(confirmation.querySelector('[data-wallet-card]'), card.name, card.stamp_goal, card.reward);
    const walletUrl = card.wallet_url;
    if (walletUrl) {
      wallet.href = walletUrl;
    } else {
      wallet.removeAttribute('href');
    }
    walletActions.hidden = !walletUrl;
    if (!dialog.open) dialog.showModal();
    title.focus();
  }

  function displayCard(card) {
    let row = cards.get(card.id);
    if (!row) {
      const item = rowTemplate.content.cloneNode(true);
      row = item.querySelector('button');
      row.dataset.cardId = card.id;
      list.prepend(item);
      cards.set(card.id, row);
    }
    row.querySelector('.loyalty-card-name').textContent = card.name;
    row.dataset.walletUrl = card.wallet_url || '';
    row.dataset.stampGoal = card.stamp_goal;
    row.dataset.reward = card.reward;
    list.hidden = false;
    empty.hidden = true;
  }

  async function submitQr(qr, current) {
    stopCamera();
    status.textContent = 'Adding your loyalty card…';
    try {
      const response = await fetch(dialog.dataset.scanUrl, {
        method: 'POST',
        body: new URLSearchParams({ csrf_token: csrf, qr }),
      });
      const card = response.headers.get('content-type')?.includes('application/json') ? await response.json() : null;
      if (!response.ok || !card) {
        throw new Error(card?.error || 'We couldn’t add this card. Please try again.');
      }
      displayCard(card);
      if (active(current)) showCard(card, card.added ? 'Card added' : 'Card already added');
    } catch (error) {
      if (active(current)) scanError(error.message);
    }
  }

  async function startCamera() {
    const current = startOperation();
    if (typeof window.jsQR !== 'function' || !context) {
      status.textContent = 'The QR reader could not load. Refresh the page and try again.';
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      status.textContent = 'Open SOGRA over HTTPS to use the camera, or choose a QR image.';
      return;
    }

    status.textContent = 'Opening the camera…';
    try {
      const camera = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: 'environment' }, width: { ideal: 960 } },
      });
      if (!active(current)) {
        camera.getTracks().forEach(track => track.stop());
        return;
      }
      stream = camera;
      video.srcObject = camera;
      await video.play();
      if (!active(current)) return;
      status.textContent = 'Place the QR code inside the frame.';
      const readFrame = () => {
        if (!active(current)) return;
        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && video.videoWidth) {
          const qr = decode(video, video.videoWidth, video.videoHeight);
          if (qr) {
            submitQr(qr, current);
            return;
          }
        }
        timer = window.setTimeout(readFrame, 160);
      };
      readFrame();
    } catch {
      if (active(current)) scanError('Camera unavailable. Check permissions or choose a QR image.');
    }
  }

  document.querySelector('#loyalty-add').addEventListener('click', () => {
    scanner.hidden = false;
    confirmation.hidden = true;
    title.textContent = 'Scan a QR code';
    dialog.showModal();
    title.focus();
    startCamera();
  });
  retry.addEventListener('click', startCamera);
  document.querySelector('#loyalty-photo-button').addEventListener('click', () => photo.click());

  photo.addEventListener('change', async () => {
    const file = photo.files[0];
    photo.value = '';
    if (!file || !dialog.open) return;
    const current = startOperation();
    status.textContent = 'Reading the QR image…';
    const url = URL.createObjectURL(file);
    try {
      const image = new Image();
      image.src = url;
      await image.decode();
      if (!active(current)) return;
      const qr = decode(image, image.naturalWidth, image.naturalHeight);
      if (qr) {
        await submitQr(qr, current);
      } else {
        scanError('No QR code was found. Try another image or scan with the camera.');
      }
    } catch {
      if (active(current)) scanError('We couldn’t read this image. Try a PNG or JPG.');
    } finally {
      URL.revokeObjectURL(url);
    }
  });

  list.addEventListener('click', event => {
    const row = event.target.closest('[data-card-id]');
    if (!row) return;
    showCard({
      name: row.querySelector('.loyalty-card-name').textContent,
      stamp_goal: Number(row.dataset.stampGoal),
      reward: row.dataset.reward,
      wallet_url: row.dataset.walletUrl,
    }, 'Loyalty card');
  });
  dialog.addEventListener('close', () => {
    if (!dialog.open) startOperation();
  });
  window.addEventListener('pagehide', startOperation);
})();
