import React from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { ChatMessage } from '@/components/chat/ChatMessage';
import type { Message } from '@/lib/chatStorage';
import '@/index.css';

const quote = 'When you stop fighting every thought, attention returns to the quiet space in which thoughts arise and pass.';

const message = {
  id: 'visual-check',
  role: 'guru',
  content: quote,
  timestamp: new Date('2026-12-11T00:00:00Z'),
  groundingState: 'grounded',
  citationsVerified: true,
  epistemicCategory: 'verbatim_evidence',
  citations: [{
    url: 'https://www.youtube.com/watch?v=vARTudIEq30&t=76s',
    title: 'Recorded teaching on attention',
    quote,
    speaker: 'Sri Krishnaji',
    speakerVerified: true,
    timestampSeconds: 76,
    playbackStartSeconds: 76,
    playbackEndSeconds: 90,
    isVerbatim: true,
    rightsCleared: true,
  }],
  verification: {
    passed: true,
    method: 'first_person_verbatim_clip_gate',
    citations_verified: true,
    direct: false,
  },
} as Message;

createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <BrowserRouter>
      <main className="mx-auto min-h-screen w-full max-w-3xl bg-background px-3 py-6 sm:px-8">
        <ChatMessage message={message} />
      </main>
    </BrowserRouter>
  </React.StrictMode>,
);
