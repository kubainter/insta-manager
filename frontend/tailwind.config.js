/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  theme: {
    extend: {
      fontFamily: {
        sans: ['-apple-system', 'BlinkMacSystemFont', '"Segoe UI"', 'Roboto', 'Helvetica', 'Arial', 'sans-serif'],
        display: ['-apple-system', 'BlinkMacSystemFont', '"Segoe UI"', 'Roboto', 'sans-serif'],
        mono: ['ui-monospace', 'SFMono-Regular', 'Menlo', 'Consolas', 'monospace'],
      },
      colors: {
        canvas: '#000000',
        surface: '#121212',
        elevated: '#1E1E1E',
        subtle: '#262626',
        ig: {
          DEFAULT: '#0077CC',
          hover: '#006FBA',
          bright: '#0095F6',
          faint: 'rgba(0, 149, 246, 0.10)',
          border: 'rgba(0, 149, 246, 0.35)',
        },
      },
      boxShadow: {
        'card-elevated': '0 1px 2px rgba(0, 0, 0, 0.4)',
        'card-hover': '0 2px 8px rgba(0, 0, 0, 0.45)',
      },
    },
  },
  content: [
    './frontend/index.html',
    './frontend/js/**/*.js',
  ],
};