import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './index.css';
import { Tooltip } from './Tooltip';
import App from './App';
import { ErrorBoundary } from './ErrorBoundary';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
      <Tooltip />
    </ErrorBoundary>
  </StrictMode>
);
