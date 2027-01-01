import {
  ArrowRight,
  CalendarCheck,
  Check,
  Megaphone,
  Sparkles,
  Target,
  TrendingUp,
  Users,
} from "lucide-react";
import Link from "next/link";

import { Button } from "@/components/ui/button";

const PILLARS = [
  {
    icon: CalendarCheck,
    title: "What to post",
    body: "A daily content plan built around your business, your audience, and what's actually working.",
  },
  {
    icon: Megaphone,
    title: "Which ad to run",
    body: "Clear ad recommendations with the reason behind them — and what result to expect.",
  },
  {
    icon: Users,
    title: "Who to follow up with",
    body: "Your warmest leads, ranked, so you spend time on the people most likely to buy.",
  },
] as const;

const STEPS = [
  {
    title: "Tell us about your business",
    body: "A few quick questions — no jargon, no setup headaches.",
  },
  {
    title: "Get your daily game plan",
    body: "Your AI advisor studies your market and tells you exactly what to do today.",
  },
  {
    title: "Grow with every action",
    body: "It learns from your results and gets sharper every week.",
  },
] as const;

export default function HomePage() {
  // First-party auth: every entry requires an account — no anonymous access.
  return (
    <div className="relative min-h-screen overflow-hidden">
      <div
        aria-hidden
        className="pointer-events-none absolute inset-x-0 -top-40 mx-auto h-[520px] max-w-4xl rounded-full bg-ai/20 blur-3xl"
      />
      <div
        aria-hidden
        className="pointer-events-none absolute inset-0 bg-[linear-gradient(to_right,var(--color-border)_1px,transparent_1px),linear-gradient(to_bottom,var(--color-border)_1px,transparent_1px)] bg-[size:56px_56px] opacity-30 [mask-image:radial-gradient(ellipse_at_top,black_20%,transparent_70%)]"
      />

      <header className="relative z-10 mx-auto flex max-w-6xl items-center justify-between px-6 py-5">
        <div className="flex items-center gap-2">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-ai text-ai-foreground shadow-glow-ai">
            <Sparkles className="h-4 w-4" />
          </span>
          <span className="text-base font-semibold tracking-tight">DM Tool</span>
        </div>
        <Button asChild variant="ghost" size="sm">
          <Link href={"/sign-in" as never}>Sign in</Link>
        </Button>
      </header>

      <main className="relative z-10">
        <section className="mx-auto grid max-w-6xl items-center gap-14 px-6 pb-20 pt-12 lg:grid-cols-2 lg:pt-20">
          <div className="space-y-7 text-center lg:text-left">
            <span className="inline-flex items-center gap-2 rounded-full border border-ai-border bg-ai-soft px-3 py-1 text-xs font-medium text-ai-soft-foreground">
              <Sparkles className="h-3.5 w-3.5" />
              Your senior marketing consultant, powered by AI
            </span>
            <h1 className="text-display">
              Your AI digital{" "}
              <span className="bg-gradient-to-r from-ai to-ai-strong bg-clip-text text-transparent">
                marketing advisor
              </span>
            </h1>
            <p className="mx-auto max-w-xl text-lg text-muted-foreground lg:mx-0">
              Know exactly what to post, which ad to run, and who to follow up
              with — every day. No marketing background required.
            </p>
            <div className="flex flex-col items-center gap-3 sm:flex-row sm:justify-center lg:justify-start">
              <Button asChild size="lg" className="h-11 px-7 shadow-glow-ai">
                <Link href={"/sign-up" as never}>
                  Get started
                  <ArrowRight className="h-4 w-4" />
                </Link>
              </Button>
              <Button asChild size="lg" variant="outline" className="h-11 px-7">
                <a href="#how-it-works">See how it works</a>
              </Button>
            </div>
            <ul className="flex flex-wrap justify-center gap-x-5 gap-y-2 text-sm text-muted-foreground lg:justify-start">
              {["Plain-language advice", "Every tip explains why", "You stay in control"].map(
                (item) => (
                  <li key={item} className="flex items-center gap-1.5">
                    <Check className="h-4 w-4 text-good" />
                    {item}
                  </li>
                ),
              )}
            </ul>
          </div>

          <CoachPreview />
        </section>

        <section className="mx-auto max-w-6xl px-6 py-20">
          <div className="mx-auto max-w-2xl space-y-3 text-center">
            <p className="text-meta uppercase text-ai">What you get</p>
            <h2 className="text-section">
              Every day, three answers that grow your business
            </h2>
          </div>
          <div className="mt-12 grid gap-5 md:grid-cols-3">
            {PILLARS.map(({ icon: Icon, title, body }) => (
              <div
                key={title}
                className="group rounded-2xl border border-border bg-card/60 p-6 backdrop-blur transition-colors hover:border-ai-border"
              >
                <span className="flex h-10 w-10 items-center justify-center rounded-xl bg-ai-soft text-ai-soft-foreground">
                  <Icon className="h-5 w-5" />
                </span>
                <h3 className="text-card-title mt-5">{title}</h3>
                <p className="mt-2 text-sm leading-relaxed text-muted-foreground">
                  {body}
                </p>
              </div>
            ))}
          </div>
        </section>

        <section id="how-it-works" className="mx-auto max-w-6xl scroll-mt-10 px-6 py-20">
          <div className="mx-auto max-w-2xl space-y-3 text-center">
            <p className="text-meta uppercase text-ai">How it works</p>
            <h2 className="text-section">From zero to a clear plan in minutes</h2>
          </div>
          <ol className="mt-12 grid gap-5 md:grid-cols-3">
            {STEPS.map(({ title, body }, i) => (
              <li key={title} className="relative rounded-2xl border border-border bg-card/60 p-6">
                <span className="text-sm font-semibold text-ai">Step {i + 1}</span>
                <h3 className="text-card-title mt-2">{title}</h3>
                <p className="mt-2 text-sm leading-relaxed text-muted-foreground">
                  {body}
                </p>
              </li>
            ))}
          </ol>
        </section>

        <section className="mx-auto max-w-6xl px-6 pb-24 pt-8">
          <div className="relative overflow-hidden rounded-3xl border border-ai-border bg-ai-soft px-8 py-14 text-center">
            <div
              aria-hidden
              className="pointer-events-none absolute -bottom-24 left-1/2 h-64 w-[36rem] -translate-x-1/2 rounded-full bg-ai/25 blur-3xl"
            />
            <div className="relative mx-auto max-w-xl space-y-5">
              <h2 className="text-section">Stop guessing. Start growing.</h2>
              <p className="text-muted-foreground">
                Get more leads and customers with advice you can act on today.
              </p>
              <Button asChild size="lg" className="h-11 px-7 shadow-glow-ai">
                <Link href={"/sign-up" as never}>
                  Create your account
                  <ArrowRight className="h-4 w-4" />
                </Link>
              </Button>
            </div>
          </div>
        </section>
      </main>

      <footer className="relative z-10 border-t border-border">
        <div className="mx-auto flex max-w-6xl flex-col items-center justify-between gap-2 px-6 py-6 text-sm text-muted-foreground sm:flex-row">
          <span>© {new Date().getFullYear()} DM Tool</span>
          <span>Your AI digital marketing consultant</span>
        </div>
      </footer>
    </div>
  );
}

function CoachPreview() {
  return (
    <div className="relative mx-auto w-full max-w-md lg:max-w-none">
      <div
        aria-hidden
        className="absolute -inset-4 rounded-[2rem] bg-ai/10 blur-2xl"
      />
      <div className="relative rounded-2xl border border-border bg-card/80 p-5 shadow-lg backdrop-blur">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-ai text-ai-foreground">
              <Sparkles className="h-3.5 w-3.5" />
            </span>
            <span className="text-sm font-semibold">AI Coach</span>
          </div>
          <span className="rounded-full bg-muted px-2.5 py-0.5 text-xs text-muted-foreground">
            Example
          </span>
        </div>

        <div className="mt-5 space-y-1">
          <p className="text-meta uppercase text-muted-foreground">Today&apos;s top move</p>
          <p className="text-card-title">
            Post a behind-the-scenes reel on Thursday evening
          </p>
        </div>

        <div className="mt-5 space-y-3 text-sm">
          <PreviewRow icon={Target} label="Why">
            Your reels got twice as many saves as photos last month.
          </PreviewRow>
          <PreviewRow icon={TrendingUp} label="Expected result">
            8–15 more profile visits this week.
          </PreviewRow>
        </div>

        <div className="mt-5 space-y-1.5">
          <div className="flex items-center justify-between text-xs">
            <span className="text-muted-foreground">Confidence</span>
            <span className="font-medium text-good">82% · High</span>
          </div>
          <div className="h-1.5 overflow-hidden rounded-full bg-muted">
            <div className="h-full w-[82%] rounded-full bg-good" />
          </div>
        </div>

        <div className="mt-5 flex gap-2">
          <span className="flex-1 rounded-lg bg-primary py-2 text-center text-xs font-medium text-primary-foreground">
            Create this reel
          </span>
          <span className="flex-1 rounded-lg border border-border py-2 text-center text-xs font-medium">
            Show another idea
          </span>
        </div>
      </div>
    </div>
  );
}

function PreviewRow({
  icon: Icon,
  label,
  children,
}: {
  icon: typeof Target;
  label: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex gap-3 rounded-xl bg-muted/60 p-3">
      <Icon className="mt-0.5 h-4 w-4 shrink-0 text-ai" />
      <div>
        <p className="text-xs font-medium text-muted-foreground">{label}</p>
        <p className="mt-0.5">{children}</p>
      </div>
    </div>
  );
}
