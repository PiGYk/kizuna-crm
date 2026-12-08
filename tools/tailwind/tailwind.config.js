// Збірка локального CSS замість cdn.tailwindcss.com (Ревізор 05.12, №993).
// Кольори бренду — змінні CSS: base.html виставляє їх з налаштувань клініки (sidebar_color / primary_color).
const kolir = (zmina) => ({ opacityValue }) => {
  if (opacityValue === undefined || /^var\(/.test(String(opacityValue))) return `var(${zmina})`
  return `color-mix(in srgb, var(${zmina}) ${Number(opacityValue) * 100}%, transparent)`
}
module.exports = {
  content: ['../../templates/**/*.html', '../../apps/**/*.py', '../../apps/**/*.html', '../../static/js/**/*.js'],
  theme: { extend: { colors: { brand: {
    dark: kolir('--brand-dark'), gold: kolir('--brand-gold'), cream: '#FFF7F3', muted: '#2a2624',
  } } } },
}
