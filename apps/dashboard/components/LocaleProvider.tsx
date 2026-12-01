'use client';

import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import en from '../messages/en.json';
import th from '../messages/th.json';

export type Locale = 'en' | 'th';
const dictionaries: Record<Locale, Record<string, string>> = { en, th };
type I18n = { locale: Locale; setLocale: (value: Locale) => void; t: (key: string, params?: Record<string, string | number>) => string };
const LocaleContext = createContext<I18n | null>(null);

export function LocaleProvider({ children, initialLocale }: { children: React.ReactNode; initialLocale: Locale }) {
  const [locale, setLocaleState] = useState(initialLocale);
  const setLocale = (value: Locale) => {
    setLocaleState(value);
    document.cookie = `nexusai_locale=${value}; Path=/; Max-Age=31536000; SameSite=Lax`;
    document.documentElement.lang = value;
  };
  useEffect(() => { document.documentElement.lang = locale; }, [locale]);
  const value = useMemo<I18n>(() => ({
    locale,
    setLocale,
    t: (key, params) => {
      let message = dictionaries[locale][key] ?? dictionaries.en[key] ?? key;
      for (const [name, replacement] of Object.entries(params ?? {})) message = message.replaceAll(`{${name}}`, String(replacement));
      return message;
    },
  }), [locale]);
  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>;
}

export function useTranslation() {
  const value = useContext(LocaleContext);
  if (!value) throw new Error('useTranslation must be used inside LocaleProvider');
  return value;
}
