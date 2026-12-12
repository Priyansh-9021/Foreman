import { useEffect, useLayoutEffect, useState } from 'react'

export type Theme = 'light' | 'dark'

const STORAGE_KEY = 'foreman.theme'
const THEME_COLOR: Record<Theme, string> = { light: '#f5f0e6', dark: '#1b2114' }

function readTheme(): Theme {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === 'dark' ? 'dark' : 'light'
  } catch {
    return 'light'
  }
}

export function useThemePreference() {
  const [theme, setTheme] = useState<Theme>(readTheme)

  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', THEME_COLOR[theme])
  }, [theme])

  useEffect(() => {
    function syncTheme(event: StorageEvent) {
      if (event.key !== STORAGE_KEY && event.key !== null) return
      try {
        if (event.storageArea === window.localStorage) setTheme(readTheme())
      } catch {
        // Storage may be disabled by the browser.
      }
    }
    window.addEventListener('storage', syncTheme)
    return () => window.removeEventListener('storage', syncTheme)
  }, [])

  function changeTheme(nextTheme: Theme) {
    setTheme(nextTheme)
    try {
      window.localStorage.setItem(STORAGE_KEY, nextTheme)
    } catch {
      // Keep the current choice in memory when storage is unavailable.
    }
  }

  return { theme, changeTheme }
}
