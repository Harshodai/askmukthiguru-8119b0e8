import { useState } from 'react';
import { Check, Copy, ExternalLink } from 'lucide-react';
import { PublicShell } from '@/components/layout/PublicShell';
import { Button } from '@/components/ui/button';
import { usePageMeta } from '@/hooks/usePageMeta';
import { TEACHERS_DISPLAY_NAME } from '@/lib/greetingConstants';

// Teacher names come from the shared display constant, not literals: the T8-02
// guru-literal guard ratchets runtime literals down (this page arrived with 4).
const TEACHERS_PROSE = TEACHERS_DISPLAY_NAME.replace(' & ', ' and ');

const LINK = 'https://askmukthiguru.lovable.app/launch';
const tag = (source: string, medium = 'social') => `${LINK}?utm_source=${source}&utm_medium=${medium}`;

interface Item { title: string; note?: string; href?: string; fields: { label: string; text: string }[] }

const ITEMS: Item[] = [
  { title: 'WhatsApp — personal message', note: 'Send one by one with the person’s name, never as a broadcast.', fields: [{ label: 'Message', text: `Hi [Name] 🙏\n\nI've been building something small and wanted you to be one of the first to see it. It's called AskMukthiGuru, a quiet space to ask questions and reflect, using recorded teachings of ${TEACHERS_PROSE}. It also has a short 3-minute practice.\n\nIt's free and still early. I'd really value your honest feedback:\n${tag('whatsapp')}\n\nIf it helps you even a little, you can join the launch list there. And if something feels off, please tell me. That helps most.` }] },
  { title: 'WhatsApp — group organizer request', note: 'Post in a group only after the organizer says yes.', fields: [{ label: 'Message', text: `Namaste [Name] 🙏\n\nI'm [Your name]. I've built a small independent website called AskMukthiGuru. It helps people reflect using recorded talks by ${TEACHERS_PROSE}, with links to the original source for each one.\n\nIt isn't an official Oneness or O&O Academy resource, and it isn't a replacement for programs, teachers or any kind of professional help.\n\nBefore sharing anything, I wanted to ask: would it be okay to post this link once in the group? If not, I completely understand. I'd also be grateful for any feedback you have:\n${tag('whatsapp')}` }] },
  { title: 'Product page', note: 'The page every message points to.', href: '/launch', fields: [{ label: 'Link', text: LINK }] },
  { title: 'Product Hunt listing', note: 'Needs a personal account. Save as draft; name ≤40, tagline ≤60, description ≤500 characters.', href: 'https://www.producthunt.com/posts/new', fields: [
    { label: 'Name', text: 'AskMukthiGuru' },
    { label: 'Tagline', text: 'Spiritual reflection, sourced teachings, guided practice' },
    { label: 'Description', text: `AskMukthiGuru brings spiritual reflection and guided practice into one place, inspired by ${TEACHERS_PROSE}. Ask a question and get recorded teaching excerpts with links to their source, or try a 3-minute Serene Mind practice. It never invents teacher quotes and says so when it has no answer. For reflection, not medical or emergency care.` },
    { label: 'Link', text: tag('producthunt', 'referral') },
    { label: 'Maker comment', text: "I'm building AskMukthiGuru to make room for reflection and practice without presenting an AI as a spiritual teacher. Every teaching shown is a recorded excerpt with its source. I'd love feedback on what helps you return to reflection, and what feels confusing." },
  ] },
  { title: "There's An AI For That listing", note: 'Check the real checkout price before paying anything.', href: 'https://theresanaiforthat.com/launch/', fields: [
    { label: 'Name', text: 'AskMukthiGuru' },
    { label: 'Short description', text: 'Spiritual reflection with sourced recorded teachings and guided practice.' },
    { label: 'Description', text: `AskMukthiGuru offers spiritual reflection and guided practices inspired by ${TEACHERS_PROSE}. Ask questions and receive recorded teaching excerpts with their source, explore inquiry guides, or take a 3-minute Serene Mind pause. It is not a spiritual teacher or medical care.` },
    { label: 'Link', text: tag('taaft', 'referral') },
  ] },
];

function CopyField({ label, text }: { label: string; text: string }) {
  const [done, setDone] = useState(false);
  const copy = async () => { await navigator.clipboard.writeText(text); setDone(true); setTimeout(() => setDone(false), 1800); };
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">{label}</span>
        <Button size="sm" variant="ghost" onClick={copy} aria-label={`Copy ${label}`} className="h-9 gap-1.5">
          {done ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}{done ? 'Copied' : 'Copy'}
        </Button>
      </div>
      <p className="whitespace-pre-wrap break-words rounded-lg border border-border bg-muted/40 p-3 text-sm leading-relaxed text-foreground">{text}</p>
    </div>
  );
}

export default function LaunchKitPage() {
  usePageMeta({ title: 'Launch kit | AskMukthiGuru', description: 'Ready-to-copy launch messages and listings for AskMukthiGuru.', noindex: true });
  return (
    <PublicShell>
      <main className="mx-auto max-w-3xl px-5 py-10 sm:px-6">
        <h1 className="font-serif text-3xl font-semibold text-foreground sm:text-4xl">Launch kit</h1>
        <p className="mt-3 text-muted-foreground">Copy-ready messages and listings. No affiliation or clinical claims — keep it that way when editing.</p>
        <div className="mt-8 space-y-6">
          {ITEMS.map((item) => (
            <section key={item.title} className="rounded-2xl border border-border bg-card p-5 shadow-sm sm:p-6">
              <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
                <div><h2 className="font-serif text-xl text-foreground">{item.title}</h2>{item.note && <p className="mt-1 text-sm text-muted-foreground">{item.note}</p>}</div>
                {item.href && <Button asChild size="sm" variant="outline" className="gap-1.5"><a href={item.href} target={item.href.startsWith('http') ? '_blank' : undefined} rel="noreferrer">Open<ExternalLink className="h-3.5 w-3.5" /></a></Button>}
              </div>
              <div className="space-y-4">{item.fields.map((f) => <CopyField key={f.label} {...f} />)}</div>
            </section>
          ))}
        </div>
      </main>
    </PublicShell>
  );
}
