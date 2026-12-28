import {defineTheme} from '@astryxdesign/core/theme';

const sans = {family: 'Avenir Next', fallbacks: 'Avenir, "Segoe UI", system-ui, sans-serif'};
export const theme = defineTheme({
  name: 'poisoncheck',
  typography: {scale: {base: 16, ratio: 1.25}, body: sans, heading: sans},
  radius: {base: 4, multiplier: 1},
  tokens: {
    '--color-accent': ['#4a1fd1', '#b19cff'],
    '--color-on-accent': ['#ffffff', '#160a3d'],
    '--color-text-accent': ['#4a1fd1', '#b19cff'],
    '--color-background-body': ['#dfe4ec', '#10131f'],
    '--color-background-surface': ['#dfe4ec', '#10131f'],
    '--color-background-card': ['#f7f8fb', '#1a1e30'],
    '--color-text-primary': ['#171a26', '#eceef6'],
    '--color-text-secondary': ['#4d5468', '#b3bacd'],
    '--color-on-error-muted': ['#a3231b', '#ff97a3'],
    '--color-on-success-muted': ['#14603f', '#62d17f'],
    '--color-on-warning-muted': ['#6b4e0a', '#f2c00b'],
    '--color-border-emphasized': ['#6f798e', '#6b7590'],
    '--color-track': ['#7f899d', '#6b7590'],
  },
});
