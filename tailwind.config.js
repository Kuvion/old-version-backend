/** @type {import('tailwindcss').Config} */
module.exports = {
    content: ['./index.template.html', './src/app.js'],
    theme: {
        extend: {
            colors: {
                bg: '#0a0a0b',
                surface: '#0c0c0e',
                surface2: '#141417',
                surface3: '#1c1c20',
                border: 'rgba(255,255,255,0.08)',
                borderStrong: 'rgba(255,255,255,0.16)',
                ink: '#f4f4f6',
                muted: '#9a9aa4',
                faint: '#6a6a74',
                marquee: '#7C4DFF',
                marqueeHi: '#A67CFF',
                gold: '#d946ef',
                goldHi: '#f0abfc',
                tmdbc: '#2dd4bf',
                kpc: '#ff8a3d',
                imdbc: '#f5c518',
                ok: '#22c55e',
                warn: '#eab308',
            },
            fontFamily: {
                display: ['Oswald', 'sans-serif'],
                sans: ['Inter', 'sans-serif'],
            },
            boxShadow: {
                card: '0 8px 24px -8px rgba(0,0,0,0.6)',
                pop: '0 20px 60px -12px rgba(0,0,0,0.75)',
                goldglow: '0 0 0 1px rgba(240,180,41,0.4), 0 8px 24px -6px rgba(240,180,41,0.25)',
            },
        },
    },
    plugins: [],
};