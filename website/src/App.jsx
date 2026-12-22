import { lazy, Suspense } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import Home from './pages/Home';

// The homepage loads first; the other pages (opened from links in WhatsApp) load on their own.
const DashboardPage = lazy(() => import('./pages/DashboardPage'));
const Pay = lazy(() => import('./pages/Pay'));
const Privacy = lazy(() => import('./pages/Privacy'));

export default function App() {
  return (
    <BrowserRouter>
      <Suspense>
        <Routes>
          <Route path="/app" element={<DashboardPage />} />
          <Route path="/pay" element={<Pay />} />
          <Route path="/privacy" element={<Privacy />} />
          <Route path="*" element={<Home />} />
        </Routes>
      </Suspense>
    </BrowserRouter>
  );
}
