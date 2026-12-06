const cityInput = document.getElementById('city');
const cityCode = document.getElementById('city-code');
const cityOptions = document.getElementById('city-options');
const cityStatus = document.getElementById('city-status');
let timer;
let controller;

function hideOptions() {
  cityOptions.hidden = true;
  cityOptions.replaceChildren();
}

function checkSelection() {
  cityInput.setCustomValidity(cityCode.value || !cityInput.value.trim() ? '' : 'Select a city from the list.');
}

function showCityStatus(message, isError = false) {
  cityStatus.textContent = message;
  cityStatus.classList.toggle('auth-field-error', isError);
  cityStatus.classList.toggle('field-help', !isError);
}

checkSelection();
cityInput.addEventListener('keydown', event => {
  if (event.key === 'ArrowDown' && !cityOptions.hidden) {
    event.preventDefault();
    cityOptions.querySelector('button').focus();
  }
});
cityInput.closest('.field').addEventListener('keydown', event => {
  if (event.key === 'Escape' && !cityOptions.hidden) {
    hideOptions();
    cityInput.focus();
  }
});

cityInput.addEventListener('input', () => {
  clearTimeout(timer);
  controller?.abort();
  cityCode.value = '';
  checkSelection();
  hideOptions();
  showCityStatus('');
  const query = cityInput.value.trim();
  if (query.length < 2) return;

  timer = setTimeout(async () => {
    controller = new AbortController();
    const { signal } = controller;
    showCityStatus('Searching cities…');
    try {
      const response = await fetch(`/api/cities?q=${encodeURIComponent(query)}`, { signal });
      if (!response.ok) throw new Error('City search unavailable');
      const cities = await response.json();
      if (signal.aborted || cityInput.value.trim() !== query) return;
      showCityStatus(cities.length ? '' : 'No matching city.', !cities.length);
      cityOptions.replaceChildren(...cities.map(city => {
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = city.label;
        button.addEventListener('click', () => {
          cityInput.value = city.label;
          cityCode.value = city.code;
          checkSelection();
          hideOptions();
          cityInput.dispatchEvent(new Event('change', { bubbles: true }));
          cityInput.focus();
        });
        item.append(button);
        return item;
      }));
      cityOptions.hidden = !cities.length;
    } catch (error) {
      if (!signal.aborted && cityInput.value.trim() === query) {
        showCityStatus('City search unavailable. Please try again.', true);
      }
    }
  }, 250);
});
