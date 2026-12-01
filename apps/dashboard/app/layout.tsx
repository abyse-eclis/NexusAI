import type { Metadata } from 'next';
import { cookies, headers } from 'next/headers';
import '@fontsource-variable/inter';
import '@fontsource-variable/noto-sans-thai';
import '@fontsource/jetbrains-mono/400.css';
import '@fontsource/jetbrains-mono/500.css';
import '@rakui/styles/rakui.css';
import './styles.css';
import Script from 'next/script';
import { themeInitScript } from '@rakui/core';
import { LocaleProvider, type Locale } from '../components/LocaleProvider';

export const metadata: Metadata = { title: 'NexusAI', description: 'Your hardware. Your models. Your AI.' };

export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  const cookieStore = await cookies();
  const saved = cookieStore.get('nexusai_locale')?.value;
  const acceptLanguage = (await headers()).get('accept-language')?.toLowerCase() ?? '';
  const locale: Locale = saved === 'th' || saved === 'en'
    ? saved
    : acceptLanguage.split(',').some((part) => part.startsWith('th')) ? 'th' : 'en';
  const appearanceCookie = cookieStore.get('nexusai_appearance')?.value;
  const appearance: { mode: string; density: string; text: string; collapsed: string } = { mode: 'system', density: 'comfortable', text: 'default', collapsed: 'false' };
  try {
    const parsed = JSON.parse(appearanceCookie ?? '{}') as Record<string, unknown>;
    if (['system', 'dark', 'light'].includes(String(parsed.mode))) appearance.mode = String(parsed.mode);
    else if (['dark', 'light'].includes(String(parsed.theme))) appearance.mode = String(parsed.theme);
    if (['compact', 'comfortable', 'spacious'].includes(String(parsed.density))) appearance.density = String(parsed.density);
    if (['small', 'default', 'large'].includes(String(parsed.text))) appearance.text = String(parsed.text);
    appearance.collapsed = parsed.collapsed === true ? 'true' : 'false';
  } catch { /* ignore malformed preference cookie */ }
  const appearanceBootstrap = `(function(){var d=document.documentElement;d.setAttribute('data-rk-style','fluent');d.setAttribute('data-rk-theme','neumorph');var m=${JSON.stringify(appearance.mode)};if(m==='system')m=window.matchMedia&&matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';d.setAttribute('data-rk-mode',m);d.style.colorScheme=m;})();`;
  return <html lang={locale} data-rk-style="fluent" data-rk-theme="neumorph" data-rk-mode="light" data-mode-pref={appearance.mode} data-density={appearance.density} data-text={appearance.text} data-collapsed={appearance.collapsed} suppressHydrationWarning><head><Script id="rakui-theme-init" strategy="beforeInteractive" dangerouslySetInnerHTML={{__html:`${themeInitScript()};${appearanceBootstrap}`}}/></head><body><LocaleProvider initialLocale={locale}>{children}</LocaleProvider></body></html>;
}
