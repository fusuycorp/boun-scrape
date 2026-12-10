import React, { useState, useEffect, useCallback } from 'react';
import { api } from '../api/client';
import { AuthContext } from './authContext';

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [authenticating, setAuthenticating] = useState(true);

  const validateSession = useCallback(async () => {
    try {
      const meData = await api.getMe();
      setUser(meData);
    } catch {
      setUser(null);
    } finally {
      setAuthenticating(false);
    }
  }, []);

  useEffect(() => {
    validateSession();
  }, [validateSession]);

  useEffect(() => {
    const handleUnauthorized = () => {
      setUser(null);
      setAuthenticating(false);
    };

    window.addEventListener('auth:unauthorized', handleUnauthorized);
    return () => {
      window.removeEventListener('auth:unauthorized', handleUnauthorized);
    };
  }, []);

  const login = async (username, password) => {
    setAuthenticating(true);
    try {
      await api.login(username, password);
      const meData = await api.getMe();
      setUser(meData);
      return true;
    } catch (error) {
      setUser(null);
      throw error;
    } finally {
      setAuthenticating(false);
    }
  };

  const logout = async () => {
    try {
      await api.logout();
    } catch {
      // Ignore network errors while clearing client auth state
    }
    setUser(null);
    setAuthenticating(false);
  };

  return (
    <AuthContext.Provider
      value={{
        user,
        authenticating,
        isAuthenticated: !!user,
        login,
        logout,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}
