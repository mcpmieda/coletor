import React from 'react';
import ReactDOM from 'react-dom/client';
import { I18nProvider } from '@heroui/react';
import InstitutionalAccess from './components/InstitutionalAccess';
import Recover from './Recover';
import { paintTheme } from './theme';
import './index.css';
document.getElementById('root')!.textContent = 'Abrindo coletor…';
// The saved theme arrives with the Coletor's first answer; until then, the one of Windows.
paintTheme('system');
// Every text is pt-BR, React Aria's own included, whatever the language of Windows.
ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><I18nProvider locale="pt-BR"><Recover><InstitutionalAccess /></Recover></I18nProvider></React.StrictMode>);
