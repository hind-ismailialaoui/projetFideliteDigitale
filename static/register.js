const cityInput = document.getElementById('city');
const cityCode = document.getElementById('city-code');
const cityOptions = document.getElementById('city-options');
const cityStatus = document.getElementById('city-status');
let suggestions = [];
let timer;
let controller;

cityInput.setCustomValidity(cityCode.value ? '' : 'Select a city from the list.');
cityInput.addEventListener('input', () => {
  clearTimeout(timer);
  controller?.abort();
  const selected = suggestions.find(city => city.label === cityInput.value);
  // Editing the label clears its INSEE code until an official suggestion is selected.
  cityCode.value = selected?.code || '';
  cityInput.setCustomValidity(selected ? '' : 'Select a city from the list.');
  cityStatus.textContent = '';
  if (selected) return;
  suggestions = [];
  cityOptions.replaceChildren();
  const query = cityInput.value.trim();
  if (query.length < 2) return;
  timer = setTimeout(async () => {
    controller = new AbortController();
    cityStatus.textContent = 'Searching cities...';
    try {
      const response = await fetch(`/api/cities?q=${encodeURIComponent(query)}`, {
        signal: controller.signal,
      });
      if (!response.ok) throw new Error('City search unavailable');
      const cities = await response.json();
      if (cityInput.value.trim() !== query) return;
      suggestions = cities;
      cityOptions.replaceChildren(...cities.map(city => {
        const option = document.createElement('option');
        option.value = city.label;
        return option;
      }));
      cityStatus.textContent = cities.length ? '' : 'No matching city.';
    } catch (error) {
      if (error.name !== 'AbortError' && cityInput.value.trim() === query) {
        cityStatus.textContent = 'City search unavailable. Please try again.';
      }
    }
  }, 250);
});
