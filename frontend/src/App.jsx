import React, { useState, useEffect, useCallback } from 'react';
import Header from './components/Layout/Header';
import Footer from './components/Layout/Footer';
import UploadSection from './components/Analyzer/UploadSection';
import ResultsSection from './components/Analyzer/ResultsSection';

import HomePage from './pages/HomePage';
import EncyclopediaPage from './pages/EncyclopediaPage';
import VerifyEmailPage from './pages/VerifyEmailPage';
import ContactPage from './pages/ContactPage';
import LoginPage from './pages/LoginPage';
import SignupPage from './pages/SignupPage';
import SettingsPage from './pages/SettingsPage';
import HistoryPage from './pages/HistoryPage';
import api, { setAccessToken, clearAccessToken, getAccessToken } from './api';

const PUBLIC_PAGES = ['home', 'contact', 'encyclopedia', 'login', 'signup', 'verify-email'];

function App() {
    const [currentPage, setCurrentPage] = useState(() => {
        if (window.location.pathname.startsWith('/verify-email/')) {
            return 'verify-email';
        }
        return 'home';
    });
    const [showResults, setShowResults] = useState(false);
    const [analysisData, setAnalysisData] = useState(null);
    const [user, setUser] = useState(null);

    const logout = useCallback(() => {
        clearAccessToken();
        setUser(null);
        api.post('/api/auth/logout/').catch(() => {});
        sessionStorage.removeItem('ingrexa_current_page');
    }, []);

    const fetchUser = useCallback(async () => {
        if (!getAccessToken()) return;
        try {
            const res = await api.get('/api/auth/me/');
            if (res.data?.success) setUser(res.data.user);
        } catch (err) {
            if (err.response?.status === 401 || err.response?.status === 403) {
                logout();
            }
        }
    }, [logout]);

    useEffect(() => {
        const onExpired = () => {
            setUser(null);
            setCurrentPage((prev) => (PUBLIC_PAGES.includes(prev) ? prev : 'login'));
        };
        window.addEventListener('ingrexa:session-expired', onExpired);
        return () => window.removeEventListener('ingrexa:session-expired', onExpired);
    }, []);

    useEffect(() => {
        const restoreSession = async () => {
            try {
                const res = await api.post('/api/auth/token/refresh/', {});
                if (res.data?.access) {
                    setAccessToken(res.data.access);
                    await fetchUser();
                }
            } catch {
                // No active refresh cookie; user remains signed out
            }
        };
        restoreSession();
    }, [fetchUser]);

    useEffect(() => {
        if (user && (currentPage === 'login' || currentPage === 'signup')) {
            setCurrentPage('analyze');
            sessionStorage.setItem('ingrexa_current_page', 'analyze');
        }
    }, [user, currentPage]);

    useEffect(() => {
        window.scrollTo(0, 0);
        const timer = setTimeout(() => window.scrollTo(0, 0), 10);
        return () => clearTimeout(timer);
    }, [currentPage, showResults]);

    const handleAnalyze = (data) => {
        setAnalysisData(data);
        setShowResults(true);
    };

    const handleAnalyzeNew = () => {
        setShowResults(false);
        setAnalysisData(null);
    };

    const handleHistorySelect = (item) => {
        const analysisWithMeta = {
            ...item.analysis_json,
            _product_meta: {
                name: item.name || item.product_name,
                brand: item.brand || item.product_brand,
                image_url: item.image_url,
                nutriscore_grade: item.grade || item.nutriscore_grade,
                nutriments: item.analysis_json?.product_info?.nutriments || null,
            },
        };
        setAnalysisData(analysisWithMeta);
        setShowResults(true);
        setCurrentPage('analyze');
        sessionStorage.setItem('ingrexa_current_page', 'analyze');
    };

    const handleNavigate = (page) => {
        if (typeof page === 'object' && page?.type === 'history_item') {
            handleHistorySelect(page.item);
            return;
        }
        if (window.location.pathname.startsWith('/verify-email/') || currentPage === 'verify-email') {
            window.history.pushState({}, '', '/');
        }
        setCurrentPage(page);
        sessionStorage.setItem('ingrexa_current_page', page);
        setShowResults(false);
    };

    const handleLoginSuccess = (token) => {
        setAccessToken(token);
        fetchUser();
    };

    const renderContent = () => {
        if (currentPage === 'verify-email') {
            return <VerifyEmailPage onNavigate={handleNavigate} />;
        }
        if (currentPage === 'home') return <HomePage onNavigate={handleNavigate} />;
        if (currentPage === 'contact') return <ContactPage />;
        if (currentPage === 'encyclopedia') return <EncyclopediaPage />;

        if (currentPage === 'login' || currentPage === 'signup') {
            return (
                <>
                    <UploadSection onAnalyze={handleAnalyze} user={user} />
                    <div className="auth-page-premium is-modal">
                        <div className="auth-bg-accent"></div>
                        {currentPage === 'login' ? (
                            <LoginPage onNavigate={handleNavigate} onLoginSuccess={handleLoginSuccess} />
                        ) : (
                            <SignupPage onNavigate={handleNavigate} onLoginSuccess={handleLoginSuccess} />
                        )}
                    </div>
                </>
            );
        }

        if (currentPage === 'settings') {
            return <SettingsPage onNavigate={handleNavigate} user={user} setUser={setUser} />;
        }
        if (currentPage === 'history') {
            return <HistoryPage onNavigate={handleNavigate} onSelectHistoryItem={handleHistorySelect} />;
        }

        if (!getAccessToken()) {
            return (
                <>
                    <UploadSection onAnalyze={handleAnalyze} user={user} />
                    <div className="auth-page-premium is-modal">
                        <div className="auth-bg-accent"></div>
                        <LoginPage onNavigate={handleNavigate} onLoginSuccess={handleLoginSuccess} />
                    </div>
                </>
            );
        }

        return !showResults || !analysisData ? (
            <UploadSection onAnalyze={handleAnalyze} user={user} />
        ) : (
            <ResultsSection data={analysisData} onAnalyzeNew={handleAnalyzeNew} />
        );
    };

    return (
        <>
            <Header onNavigate={handleNavigate} currentPage={currentPage} user={user} setUser={setUser} />
            {currentPage === 'home' ? (
                renderContent()
            ) : (
                <main className="main-content">{renderContent()}</main>
            )}
            <Footer />
        </>
    );
}

export default App;
