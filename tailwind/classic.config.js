// login, signup, password reset, Classic (desktop and phone)
const t = n => `${__dirname}/../logic/templates/${n}.html`;
module.exports = {
  content: ['dual_login', 'signup', 'forgot_password', 'reset_password', 'classic_desktop', 'classic_mobile',
            '_theme_menu', '_canvas_promo', '_canvas_tag'].map(t),
  theme: { extend: {
    fontFamily: { sans: ['Inter', 'sans-serif'] },
    colors: { base: '#111520', accent: '#fcd34d', 'accent-pressed': '#eab308' },
  } },
};
