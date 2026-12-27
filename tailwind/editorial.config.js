// Editorial on phones
const t = n => `${__dirname}/../logic/templates/${n}.html`;
module.exports = {
  content: ['editorial_mobile', '_theme_menu', '_canvas_promo', '_canvas_tag'].map(t),
  theme: { extend: {
    fontFamily: { sans: ['DM Sans', 'sans-serif'], serif: ['Fraunces', 'serif'] },
    colors: { base: '#121210', fg: '#e7e5e4', accent: '#ea580c', 'accent-soft': '#431407',
              muted: '#78716c', card: '#1c1a17', bordercol: '#2e2a27' },
  } },
};
