import { useEffect, useState } from 'react';
import { Capacitor } from '@capacitor/core';
import { Bell, BellRing, Monitor, Moon, Smartphone, Sun } from 'lucide-react';
import { cn } from '@/lib/utils';
import { normalizeSarvamVoice, SARVAM_VOICES } from '@/lib/sarvamVoices';
import {
  fireTestReminder,
  getNotificationPermission,
  requestNotificationPermission,
  type NotificationPermissionResult,
} from '@/hooks/useMeditationReminder';
import { useWebPush } from '@/hooks/useWebPush';
import {
  getNativePushStatus,
  requestNativePushOptIn,
  unregisterNativePush,
  type NativePushStatus,
} from '@/components/common/PushNotificationsManager';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Slider } from '@/components/ui/slider';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { useToast } from '@/hooks/use-toast';
import { useTranslation } from 'react-i18next';
import type { ThemePreference, UserProfile } from '@/lib/profileStorage';

const themes: { value: ThemePreference; label: string; icon: typeof Sun }[] = [
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
  { value: 'system', label: 'System', icon: Monitor },
];

// bulbul:v3 voices — derived from shared SARVAM_VOICES singleton
const voiceOptions = SARVAM_VOICES.map((v) => ({
  value: v.id,
  label: v.label,
  gender: v.gender,
  hint: v.hint,
}));

const normalizeVoice = (voice?: string): string => normalizeSarvamVoice(voice);

const formatTime = (mins: number): string => {
  const h = Math.floor(mins / 60).toString().padStart(2, '0');
  const m = (mins % 60).toString().padStart(2, '0');
  return `${h}:${m}`;
};

interface PreferencesCardProps {
  form: UserProfile;
  patch: <K extends keyof UserProfile>(key: K, value: UserProfile[K]) => void;
  applyThemeNow: (theme: ThemePreference) => void;
}

/** Appearance + Audio + In-tab & Background Push Notifications merged into one Preferences card. */
export const PreferencesCard = ({ form, patch, applyThemeNow }: PreferencesCardProps) => {
  const { t } = useTranslation();
  const { toast } = useToast();
  const isNative = Capacitor.isNativePlatform();
  const webPush = useWebPush();
  const [notificationPermission, setNotificationPermission] = useState<NotificationPermissionResult>(() =>
    getNotificationPermission(),
  );
  const [nativeStatus, setNativeStatus] = useState<NativePushStatus>({
    permission: isNative ? 'prompt' : 'unsupported',
    registered: false,
  });
  const [nativeLoading, setNativeLoading] = useState(false);

  useEffect(() => {
    setNotificationPermission(getNotificationPermission());
  }, []);

  useEffect(() => {
    if (!isNative) return;
    let cancelled = false;
    const loadNativeStatus = async () => {
      const next = await getNativePushStatus();
      if (!cancelled) setNativeStatus(next);
    };
    void loadNativeStatus();
    const onNativeChanged = () => {
      void loadNativeStatus();
    };
    window.addEventListener('askmukthiguru:native_push_changed', onNativeChanged);
    return () => {
      cancelled = true;
      window.removeEventListener('askmukthiguru:native_push_changed', onNativeChanged);
    };
  }, [isNative]);

  const mapWebPushError = (code: string | null): string => {
    switch (code) {
      case 'not_authenticated':
        return t('profile.push.signInRequired', 'Please sign in to save your push notification subscription.');
      case 'subscription_save_failed':
        return t('profile.push.saveFailed', 'Could not save your push subscription. Please try again.');
      case 'subscription_delete_failed':
        return t('profile.push.unsubscribeFailed', 'Could not remove your push subscription. Please try again.');
      case 'permission_denied':
        return t('profile.push.permissionDenied', 'Notifications are blocked in your browser settings. Allow notifications for this site to enable background web push.');
      case 'vapid_key_missing':
        return t('profile.push.notConfigured', 'Background web push is not configured for this environment.');
      case 'push_unsupported':
      case 'service_worker_probe_aborted':
      case 'service_worker_probe_failed':
        return t('profile.push.unsupported', 'Background web push is not supported in this browser.');
      default:
        return code || t('profile.push.genericError', 'Could not update background push notifications.');
    }
  };

  const handleEnableWebPush = async () => {
    const ok = await webPush.subscribe();
    if (ok) {
      setNotificationPermission('granted');
      toast({
        title: t('profile.push.enabledTitle', 'Background web push enabled'),
        description: t('profile.push.enabledDesc', 'You will receive one daily teaching notification even when this tab is closed.'),
      });
      return;
    }
    setNotificationPermission(getNotificationPermission());
    const latestError = typeof webPush.getLastError === 'function' ? webPush.getLastError() : webPush.error;
    toast({
      title: t('profile.push.enableFailedTitle', 'Could not enable web push'),
      description: mapWebPushError(latestError ?? webPush.error),
      variant: 'destructive',
    });
  };

  const handleDisableWebPush = async () => {
    const ok = await webPush.unsubscribe();
    if (ok) {
      toast({
        title: t('profile.push.disabledTitle', 'Background web push turned off'),
        description: t('profile.push.disabledDesc', 'This browser has been unsubscribed from daily teaching pushes.'),
      });
      return;
    }
    toast({
      title: t('profile.push.disableFailedTitle', 'Could not unsubscribe'),
      description: t('profile.push.unsubscribeFailed', 'Could not remove your push subscription. Please try again.'),
      variant: 'destructive',
    });
  };

  const handleEnableNativePush = async () => {
    setNativeLoading(true);
    try {
      const res = await requestNativePushOptIn();
      const refreshed = await getNativePushStatus();
      setNativeStatus(refreshed);
      if (res.ok) {
        toast({
          title: t('profile.push.nativeEnabledTitle', 'Device notifications enabled'),
          description: t('profile.push.nativeEnabledDesc', 'This device is registered for daily teaching notifications.'),
        });
      } else {
        toast({
          title: t('profile.push.nativeEnableFailedTitle', 'Could not enable push notifications'),
          description: res.error === 'permission_denied'
            ? t('profile.push.nativePermissionDenied', 'Push notifications are blocked in device settings.')
            : t('profile.push.nativeRegisterFailed', 'Could not register this device for push notifications. Please try again.'),
          variant: 'destructive',
        });
      }
    } finally {
      setNativeLoading(false);
    }
  };

  const handleDisableNativePush = async () => {
    setNativeLoading(true);
    try {
      const res = await unregisterNativePush();
      const refreshed = await getNativePushStatus();
      setNativeStatus(refreshed);
      if (res.ok) {
        toast({
          title: t('profile.push.nativeDisabledTitle', 'Device notifications turned off'),
          description: t('profile.push.nativeDisabledDesc', 'This device was unregistered from daily teaching pushes.'),
        });
      } else {
        toast({
          title: t('profile.push.nativeDisableFailedTitle', 'Could not turn off device notifications'),
          description: t('profile.push.unsubscribeFailed', 'Could not remove your push subscription. Please try again.'),
          variant: 'destructive',
        });
      }
    } finally {
      setNativeLoading(false);
    }
  };

  return (
    <Card className="rounded-2xl border border-hairline bg-card shadow-sm">
      <CardHeader className="pb-4">
        <CardTitle className="text-lg font-serif font-semibold text-foreground">
          {t('profile.preferences.title', 'Preferences')}
        </CardTitle>
        <CardDescription>
          {t('profile.preferences.subtitle', 'Theme, voice, and meditation reminders live here.')}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-0">
        <section aria-label={t('profile.appearance.title', 'Appearance')} className="pb-6">
          <h3 className="text-[10px] uppercase tracking-[0.14em] font-medium text-muted-foreground">
            {t('profile.appearance.title', 'Appearance')}
          </h3>
          <div className="grid grid-cols-3 gap-2 sm:gap-3 mt-3">
            {themes.map(theme => (
              <button
                key={theme.value}
                type="button"
                onClick={() => {
                  patch('theme', theme.value);
                  applyThemeNow(theme.value);
                }}
                className={cn(
                  "flex flex-col items-center justify-center gap-2 p-2.5 sm:p-3 rounded-xl border border-hairline transition-all min-h-[44px] min-w-0",
                  form.theme === theme.value
                    ? "bg-ojas/5 border-ojas text-ojas ring-1 ring-ojas/30"
                    : "bg-card hover:bg-muted/30 text-muted-foreground hover:text-foreground"
                )}
              >
                <theme.icon className="w-5 h-5 shrink-0" />
                <span className="text-xs font-medium text-center break-words">{t(`profile.theme.${theme.value}`, theme.label)}</span>
              </button>
            ))}
          </div>
        </section>

        <section aria-label={t('profile.audio.title', 'Audio')} className="py-6 border-t border-hairline space-y-6">
          <h3 className="text-[10px] uppercase tracking-[0.14em] font-medium text-muted-foreground">
            {t('profile.audio.title', 'Audio')}
          </h3>
          <div className="flex items-center justify-between gap-4">
            <div className="space-y-0.5 min-w-0">
              <Label>{t('profile.audio.enableVoice', 'Voice answers')}</Label>
              <p className="text-xs text-muted-foreground">{t('profile.audio.enableVoiceSubtitle', 'Listen to teachings read aloud')}</p>
            </div>
            <Switch
              checked={form.ttsEnabled}
              onCheckedChange={(v) => patch('ttsEnabled', v)}
            />
          </div>

          {form.ttsEnabled && (
            <div className="space-y-4 pt-2">
              <div className="flex items-center justify-between gap-4">
                <div className="space-y-0.5 min-w-0">
                  <Label>{t('profile.audio.autoplay', 'Read answers aloud automatically')}</Label>
                  <p className="text-xs text-muted-foreground">{t('profile.audio.autoplaySubtitle', 'Read each teaching aloud as it arrives')}</p>
                </div>
                <Switch
                  checked={form.voiceAutoplay ?? false}
                  onCheckedChange={(v) => patch('voiceAutoplay', v)}
                />
              </div>

              <div className="flex justify-between text-xs text-muted-foreground">
                <Label>{t('profile.audio.speechRate', 'Speech rate')}</Label>
                <span>{form.ttsRate}x</span>
              </div>
              <Slider
                value={[form.ttsRate]}
                min={0.5}
                max={1.5}
                step={0.1}
                onValueChange={([v]) => patch('ttsRate', v)}
              />

              <div className="space-y-2 pt-2">
                <Label>{t('profile.audio.voiceName', 'Voice')}</Label>
                <p className="text-xs text-muted-foreground">{t('profile.audio.voiceSubtitle', 'Choose the voice that reads to you')}</p>
                <Select value={normalizeVoice(form.preferredVoice)} onValueChange={(v) => patch('preferredVoice', v)}>
                  <SelectTrigger className="rounded-xl min-h-[44px]">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {voiceOptions.map(v => (
                      <SelectItem key={v.value} value={v.value}>
                        <span className="font-medium">{v.label}</span>
                        <span className="ml-2 text-xs text-muted-foreground">{t(`settings.voiceGender_${v.gender}`, v.gender === 'female' ? 'Female' : 'Male')} · {t(`settings.voiceHint_${v.value}`, v.hint)}</span>
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>
          )}
        </section>

        {/* Section 1: In-tab meditation reminders */}
        <section aria-label={t('profile.reminders.inTabTitle', 'In-tab meditation reminders')} className="py-6 border-t border-hairline space-y-5">
          <div className="space-y-1">
            <h3 className="text-[10px] uppercase tracking-[0.14em] font-medium text-muted-foreground">
              {t('profile.reminders.inTabTitle', 'In-tab meditation reminders')}
            </h3>
            <p className="text-xs text-muted-foreground leading-relaxed">
              {t('profile.reminders.inTabSubtitle', 'Fires an in-app toast and optional browser notification only while an AskMukthiGuru tab is open. Saved on this device.')}
            </p>
          </div>

          <div className="flex items-start sm:items-center justify-between gap-4">
            <div className="space-y-0.5 min-w-0">
              <Label htmlFor="in-tab-reminders-switch" className="flex items-center gap-2 flex-wrap">
                <span>{t('profile.reminders.daily', 'Daily reminder')}</span>
                {form.meditationReminders ? <BellRing className="w-3.5 h-3.5 text-ojas shrink-0" /> : <Bell className="w-3.5 h-3.5 shrink-0" />}
              </Label>
              <p className="text-xs text-muted-foreground">
                {t('profile.reminders.inTabHint', 'Pause or change your reminder time anytime.')}
              </p>
            </div>
            <Switch
              id="in-tab-reminders-switch"
              aria-label={t('profile.reminders.inTabSwitchAria', 'Enable in-tab meditation reminders')}
              checked={form.meditationReminders}
              onCheckedChange={async (v) => {
                if (v) {
                  const permission = await requestNotificationPermission();
                  setNotificationPermission(permission);
                  if (permission !== 'granted') {
                    toast({
                      title: permission === 'unsupported'
                        ? t('profile.reminders.unsupportedTitle', 'Browser notifications unavailable')
                        : t('profile.reminders.permissionsRequired', 'Permissions required'),
                      description: permission === 'unsupported'
                        ? t('profile.reminders.unsupportedDescription', 'This browser does not support desktop or OS notifications for reminders.')
                        : t('profile.reminders.permissionsDescription', 'Please enable notifications in your browser settings to use reminders.'),
                      variant: 'destructive',
                    });
                    return;
                  }
                }
                patch('meditationReminders', v);
              }}
            />
          </div>

          {notificationPermission === 'denied' && (
            <p className="text-xs text-destructive leading-relaxed" role="status">
              {t('profile.reminders.blockedStatus', 'Browser notifications are blocked in site settings. Allow notifications for this site to turn on reminders.')}
            </p>
          )}
          {notificationPermission === 'unsupported' && (
            <p className="text-xs text-muted-foreground leading-relaxed" role="status">
              {t('profile.reminders.unsupportedStatus', 'Browser notifications are not supported on this browser or device.')}
            </p>
          )}

          {form.meditationReminders && (
            <div className="space-y-4 pt-1">
              <div className="flex flex-wrap justify-between items-center gap-2">
                <Label className="text-xs text-muted-foreground uppercase tracking-wider">{t('profile.reminders.scheduledFor', 'Scheduled for')}</Label>
                <Badge variant="outline" className="text-ojas border-hairline bg-ojas/5">
                  {formatTime(form.reminderTimeMinutes)}
                </Badge>
              </div>
              <Slider
                value={[form.reminderTimeMinutes]}
                min={0}
                max={1439}
                step={15}
                onValueChange={([v]) => patch('reminderTimeMinutes', v)}
              />
              <div className="flex justify-end pt-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="min-h-[36px] text-xs gap-2 rounded-xl border-hairline"
                  onClick={() => fireTestReminder(toast)}
                >
                  <Bell className="w-3.5 h-3.5" /> {t('profile.reminders.test', 'Send test reminder')}
                </Button>
              </div>
            </div>
          )}
        </section>

        {/* Section 2: Background Web Push OR Native Device Push (daily teachings) */}
        <section
          aria-label={isNative ? t('profile.push.nativeTitle', 'Device push notifications (daily teachings)') : t('profile.push.webTitle', 'Background Web Push (daily teachings)')}
          className="py-6 border-t border-hairline space-y-4"
        >
          {isNative ? (
            <>
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-[10px] uppercase tracking-[0.14em] font-medium text-muted-foreground flex items-center gap-1.5">
                    <Smartphone className="w-3.5 h-3.5 text-ojas" aria-hidden="true" />
                    <span>{t('profile.push.nativeTitle', 'Device push notifications (daily teachings)')}</span>
                  </h3>
                  <Badge variant="outline" className="text-[10px] border-hairline">
                    {nativeStatus.registered
                      ? t('profile.push.statusActive', 'Active on this device')
                      : nativeStatus.permission === 'denied'
                        ? t('profile.push.nativeStatusBlocked', 'Blocked in settings')
                        : t('profile.push.nativeStatusOff', 'Off')}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground leading-relaxed">
                  {t('profile.push.nativeSubtitle', 'Receive one daily teaching notification on this device even when the app is closed. Only your device push token is stored; turn off anytime.')}
                </p>
              </div>

              {nativeStatus.permission === 'denied' ? (
                <p className="text-xs text-destructive leading-relaxed" role="status">
                  {t('profile.push.nativePermissionDenied', 'Push notifications are blocked in device settings.')}
                </p>
              ) : nativeStatus.registered ? (
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span className="text-xs text-muted-foreground">
                    {t('profile.push.nativeRegisteredDesc', 'Registered to receive daily teachings.')}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={nativeLoading}
                    onClick={() => void handleDisableNativePush()}
                    className="min-h-[44px] rounded-xl border-hairline w-full sm:w-auto"
                  >
                    {nativeLoading
                      ? t('profile.push.updating', 'Updating…')
                      : t('profile.push.nativeDisableBtn', 'Disable device push')}
                  </Button>
                </div>
              ) : (
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span className="text-xs text-muted-foreground">
                    {t('profile.push.nativeNotRegisteredDesc', 'Not registered on this device yet.')}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={nativeLoading}
                    onClick={() => void handleEnableNativePush()}
                    className="min-h-[44px] rounded-xl border-ojas/40 text-ojas hover:bg-ojas/10 w-full sm:w-auto"
                  >
                    {nativeLoading
                      ? t('profile.push.updating', 'Updating…')
                      : t('profile.push.nativeEnableBtn', 'Enable device push')}
                  </Button>
                </div>
              )}
            </>
          ) : (
            <>
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-[10px] uppercase tracking-[0.14em] font-medium text-muted-foreground">
                    {t('profile.push.webTitle', 'Background Web Push (daily teachings)')}
                  </h3>
                  <Badge variant="outline" className="text-[10px] border-hairline">
                    {!webPush.supported || webPush.permission === 'unsupported'
                      ? t('profile.push.statusUnsupported', 'Unsupported')
                      : !webPush.vapidConfigured
                        ? t('profile.push.statusNotConfigured', 'Not configured')
                        : webPush.permission === 'denied'
                          ? t('profile.push.statusBlocked', 'Blocked')
                          : webPush.subscribed
                            ? t('profile.push.statusSubscribed', 'Subscribed')
                            : t('profile.push.statusOff', 'Not subscribed')}
                  </Badge>
                </div>
                <p className="text-xs text-muted-foreground leading-relaxed">
                  {t('profile.push.webSubtitle', 'Receive one daily teaching notification in the background even when this tab is closed. Saved to your signed-in account; unsubscribe anytime.')}
                </p>
              </div>

              {!webPush.supported || webPush.permission === 'unsupported' ? (
                <p className="text-xs text-muted-foreground leading-relaxed" role="status">
                  {t('profile.push.unsupported', 'Background web push is not supported in this browser.')}
                </p>
              ) : !webPush.vapidConfigured ? (
                <p className="text-xs text-muted-foreground leading-relaxed" role="status">
                  {t('profile.push.notConfigured', 'Background web push is not configured for this environment.')}
                </p>
              ) : webPush.permission === 'denied' ? (
                <p className="text-xs text-destructive leading-relaxed" role="status">
                  {t('profile.push.permissionDenied', 'Notifications are blocked in your browser settings. Allow notifications for this site to enable background web push.')}
                </p>
              ) : webPush.subscribed ? (
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span className="text-xs text-muted-foreground">
                    {t('profile.push.subscribedDesc', 'Daily teaching background push is active for this browser.')}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={webPush.loading}
                    onClick={() => void handleDisableWebPush()}
                    className="min-h-[44px] rounded-xl border-hairline w-full sm:w-auto"
                  >
                    {webPush.loading
                      ? t('profile.push.updating', 'Updating…')
                      : t('profile.push.unsubscribeBtn', 'Unsubscribe from Web Push')}
                  </Button>
                </div>
              ) : (
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <span className="text-xs text-muted-foreground">
                    {t('profile.push.notSubscribedDesc', 'Turn on to receive a daily teaching notification while away.')}
                  </span>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={webPush.loading}
                    onClick={() => void handleEnableWebPush()}
                    className="min-h-[44px] rounded-xl border-ojas/40 text-ojas hover:bg-ojas/10 w-full sm:w-auto"
                  >
                    {webPush.loading
                      ? t('profile.push.updating', 'Updating…')
                      : t('profile.push.enableBtn', 'Enable Background Web Push')}
                  </Button>
                </div>
              )}

              {webPush.error && (
                <p className="text-xs text-destructive leading-relaxed" role="status">
                  {mapWebPushError(webPush.error)}
                </p>
              )}
            </>
          )}
        </section>

        {/* Transparency note */}
        <section aria-label={t('profile.preferences.transparencyLabel', 'Data & notifications transparency')} className="pt-4 border-t border-hairline">
          <p className="text-xs text-muted-foreground leading-relaxed">
            {t('profile.preferences.transparencyNote', 'Local vs. cloud: Theme, voice playback, and in-tab reminder schedules stay on this device and can be cleared anytime in Account & Data. Background push saves only your browser or device delivery subscription to your account until you unsubscribe or sign out.')}
          </p>
        </section>
      </CardContent>
    </Card>
  );
};
