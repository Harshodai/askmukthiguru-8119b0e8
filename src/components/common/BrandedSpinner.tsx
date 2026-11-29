import { motion, useReducedMotion } from 'framer-motion';
import { cn } from '@/lib/utils';

type GoldenOrbLoaderProps = {
  className?: string;
  size?: 'sm' | 'md' | 'lg';
  label?: string;
  showLabel?: boolean;
};

const orbSizes = {
  sm: { shell: 'h-5 w-5', image: 'h-3.5 w-3.5', halo: 'h-8 w-8' },
  md: { shell: 'h-10 w-10', image: 'h-7 w-7', halo: 'h-16 w-16' },
  lg: { shell: 'h-24 w-24', image: 'h-[4.5rem] w-[4.5rem]', halo: 'h-36 w-36' },
} as const;

/** A calm, tactile loader built from the same Golden Orb used by Voice Mode. */
export const GoldenOrbLoader = ({
  className,
  size = 'md',
  label = 'Loading',
  showLabel = false,
}: GoldenOrbLoaderProps) => {
  const reduceMotion = useReducedMotion();
  const dimensions = orbSizes[size];

  return (
    <div
      className={cn('relative inline-flex items-center justify-center', className)}
      role="status"
      aria-label={label}
      data-testid="golden-orb-loader"
    >
      <motion.div
        aria-hidden="true"
        className={cn('absolute rounded-full bg-amber-400/20 blur-xl', dimensions.halo)}
        animate={reduceMotion ? { opacity: 0.55, scale: 1 } : { opacity: [0.35, 0.7, 0.35], scale: [0.88, 1.08, 0.88] }}
        transition={reduceMotion ? { duration: 0 } : { duration: 2.8, repeat: Infinity, ease: 'easeInOut' }}
      />
      <motion.div
        aria-hidden="true"
        className={cn(
          'relative z-10 overflow-hidden rounded-full border border-amber-300/70 bg-amber-950/30 shadow-[0_0_22px_rgba(245,158,11,0.45)]',
          dimensions.shell,
        )}
        animate={reduceMotion ? { rotate: 0, scale: 1 } : { rotate: 360, scale: [0.98, 1.03, 0.98] }}
        transition={
          reduceMotion
            ? { duration: 0 }
            : { rotate: { duration: 12, repeat: Infinity, ease: 'linear' }, scale: { duration: 2.8, repeat: Infinity, ease: 'easeInOut' } }
        }
      >
        <img
          src="/images/ekam-golden-orb-lotus-square.png"
          alt=""
          className={cn('absolute left-1/2 top-1/2 max-w-none -translate-x-1/2 -translate-y-1/2 object-cover', dimensions.image)}
        />
        <span className="absolute inset-0 rounded-full bg-[radial-gradient(circle_at_32%_25%,rgba(255,255,255,0.65),transparent_32%),radial-gradient(circle,transparent_45%,rgba(120,53,15,0.3)_100%)]" />
      </motion.div>
      {showLabel && <span className="sr-only">{label}</span>}
    </div>
  );
};

/**
 * Full-viewport branded loading spinner.
 * Used as the global Suspense fallback to replace bare "Loading..." text.
 * Respects prefers-reduced-motion.
 */
export const BrandedSpinner = () => (
  <div className="flex h-dvh w-full flex-col items-center justify-center gap-4 bg-background">
    <GoldenOrbLoader size="lg" label="Loading AskMukthiGuru" />
    <motion.p
      className="text-sm font-medium tracking-wide text-muted-foreground"
      initial={{ opacity: 0, y: 4 }}
      animate={{ opacity: 0.7, y: 0 }}
      transition={{ duration: 0.4, delay: 0.15 }}
    >
      AskMukthiGuru
    </motion.p>
  </div>
);

/**
 * Compact loading state for panels and tables (BrandedSpinner is full-viewport).
 * CSS-only spin; motion-reduce stops it.
 */
export const InlineSpinner = ({ className = '' }: { className?: string }) => (
  <div className={cn('flex items-center justify-center gap-2', className)}>
    <GoldenOrbLoader size="sm" label="Loading" />
    <span className="text-sm text-muted-foreground">Loading</span>
  </div>
);
