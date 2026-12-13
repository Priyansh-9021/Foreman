import { Moon, Sun } from 'lucide-react'
import type { Theme } from './theme-preference'
import './theme.css'

export type ThemeToggleProps = {
  theme: Theme
  onThemeChange: (theme: Theme) => void
  className?: string
}

export function ThemeToggle({ theme, onThemeChange, className }: ThemeToggleProps) {
  const dark = theme === 'dark'
  const Icon = dark ? Sun : Moon

  return (
    <button
      className={['theme-toggle', className].filter(Boolean).join(' ')}
      type="button"
      aria-label="Dark olive mode"
      aria-pressed={dark}
      title={dark ? 'Switch to light mode' : 'Switch to dark olive mode'}
      onClick={() => onThemeChange(dark ? 'light' : 'dark')}
    >
      <Icon size={18} aria-hidden="true" />
      <span aria-hidden="true">Dark mode</span>
      <span className="theme-toggle__track" aria-hidden="true" />
    </button>
  )
}
