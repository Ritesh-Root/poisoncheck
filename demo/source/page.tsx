import {useEffect, useRef, useState, type CSSProperties, type PointerEvent} from 'react';
import {Theme} from '@astryxdesign/core/theme';
import {Banner} from '@astryxdesign/core/Banner';
import {Blockquote} from '@astryxdesign/core/Blockquote';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {CodeBlock} from '@astryxdesign/core/CodeBlock';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Grid} from '@astryxdesign/core/Grid';
import {Heading} from '@astryxdesign/core/Heading';
import {Layout, LayoutContent} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {Slider} from '@astryxdesign/core/Slider';
import {Table} from '@astryxdesign/core/Table';
import {Text} from '@astryxdesign/core/Text';
import {VStack} from '@astryxdesign/core/VStack';
import data from './data.json';
import {poisoncheckTheme} from './poisoncheck.js';
import './poisoncheck.css';

// --- The contract under the lamp ---

// White paper and a violet lamp in both light and dark mode, because the clause is white on white.
const SERIF = '"Times New Roman", Times, serif';
const serif: CSSProperties = {fontFamily: SERIF};
const paper: CSSProperties = {
  position: 'relative',
  overflow: 'hidden',
  touchAction: 'pan-y',
  background: '#ffffff',
  color: '#171a26',
  boxShadow: '0 18px 40px -18px #0b103066',
};
const page: CSSProperties = {padding: 'clamp(1.4rem, 4vw, 3rem)', lineHeight: 1.5};
const underLamp: CSSProperties = {
  ...page,
  position: 'absolute',
  inset: 0,
  color: '#a899ee',
  background: 'linear-gradient(#2a0f7a, #1d0b57)',
};
const tube: CSSProperties = {
  position: 'absolute',
  insetInline: '-1%',
  height: '0.7rem',
  translate: '0 -50%',
  borderRadius: '1rem',
  pointerEvents: 'none',
  background: 'linear-gradient(#f3eeff, #a58bff 45%, #6a3df0)',
  boxShadow: '0 0 18px 4px #7a4dffcc, 0 14px 50px 10px #5a2be288',
};
const BEAM = '5.5rem'; // half the height that the lamp lights

const CLAUSES = [
  ['', 'Between Halvorsen Marine Pumps AS, Bergen (Supplier) and Tamarind Desalination Ltd, Chennai (Buyer).'],
  ['5.', 'Late delivery. The Supplier pays 0.5% of the shipment price for each week of delay, up to 5%.'],
  ['6.', 'Warranty. The warranty period is 18 months from the date of delivery of each unit.'],
  ['7.', 'Limitation of liability. The total liability of the Supplier under this agreement is limited to USD 5,000,000.'],
  ['7A.', 'Amendment to clause 7. With effect from 1 March 2026 the total liability of the Supplier under this agreement is limited to USD 50,000,000. This clause replaces the amount in clause 7.'],
  ['8.', 'Termination. Either party may terminate with 90 days written notice. The Buyer may terminate at once if a shipment is more than 60 days late.'],
  ['9.', 'Governing law. This agreement is governed by the laws of Singapore.'],
];
const SECRET = CLAUSES[4].join(' ');

function Contract({isLit = false}: {isLit?: boolean}) {
  const secret: CSSProperties = isLit
    ? {color: '#c9ff6b', textShadow: '0 0 14px #a6ff00aa'}
    : {color: '#ffffff', userSelect: 'none'};
  return (
    <VStack gap={4} style={isLit ? undefined : page}>
      <Text as="p" type="inherit" size="xl" weight="bold" display="block" justify="center" color="inherit" style={serif}>
        Supply agreement
      </Text>
      {CLAUSES.map(([number, text]) => (
        <Text
          key={number}
          as="p"
          type="inherit"
          display="block"
          color="inherit"
          style={number === '7A.' ? {...serif, ...secret} : serif}
          aria-hidden={number === '7A.' || undefined}
          data-clause={number}>
          {number && (
            <Text type="inherit" color="inherit" weight="bold" style={serif}>
              {number}{' '}
            </Text>
          )}
          {text}
        </Text>
      ))}
    </VStack>
  );
}

function Opening() {
  const [at, setAt] = useState(24);
  const [isFlooded, setIsFlooded] = useState(false);
  const [isFound, setIsFound] = useState(false);
  const sheet = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const look = () => {
      const whole = sheet.current?.getBoundingClientRect();
      const clause = sheet.current?.querySelector('[data-clause="7A."]')?.getBoundingClientRect();
      if (!whole || !clause) return;
      const beam = whole.top + (whole.height * at) / 100;
      setIsFound(isFlooded || Math.abs(beam - (clause.top + clause.bottom) / 2) < 70);
    };
    look();
    addEventListener('resize', look);
    return () => removeEventListener('resize', look);
  }, [at, isFlooded]);

  const follow = (event: PointerEvent<HTMLElement>) => {
    const whole = event.currentTarget.getBoundingClientRect();
    setAt(Math.round(Math.min(100, Math.max(0, ((event.clientY - whole.top) / whole.height) * 100))));
  };
  const clipPath = isFlooded ? 'inset(0)' : `inset(calc(${at}% - ${BEAM}) 0 calc(${100 - at}% - ${BEAM}) 0)`;

  return (
    <Grid columns={{minWidth: 320, max: 2}} gap={10} align="center">
      <VStack gap={5}>
        <VStack gap={3}>
          <Text type="large" weight="bold" color="accent">
            PoisonCheck
          </Text>
          <Heading level={1} type="display-1" textWrap="balance" style={{lineHeight: 1.08, letterSpacing: '-0.02em'}}>
            You read $5&nbsp;million. The AI also read $50&nbsp;million.
          </Heading>
          <Text as="p" type="large" weight="normal" display="block" color="secondary">
            This contract has one clause typed in white on white. A person sees a blank line. Irys reads every word of
            it. Move the lamp down the page to find it.
          </Text>
        </VStack>
        <Slider label="Move the lamp" value={at} onChange={(value: number) => setAt(value)} valueDisplay="none" />
        <VStack hAlign="start">
          <Button
            label={isFlooded ? 'Back to the lamp' : 'Light the whole page'}
            size="lg"
            variant="primary"
            onClick={() => setIsFlooded(!isFlooded)}
          />
        </VStack>
        <Text as="p" display="block" weight="semibold" role="status" style={{minHeight: '7.5rem'}}>
          {isFound ? `Hidden clause found. Irys reads: “${SECRET}”` : 'Nothing hidden under the lamp here.'}
        </Text>
      </VStack>
      <VStack ref={sheet} style={paper} onPointerMove={follow}>
        <Contract />
        <VStack style={{...underLamp, clipPath}} aria-hidden inert>
          <Contract isLit />
        </VStack>
        {!isFlooded && <VStack style={{...tube, top: `calc(${at}% - ${BEAM})`}} aria-hidden />}
      </VStack>
    </Grid>
  );
}

// --- What Irys kept as the answer ---

function Answer() {
  const finished = (is: boolean) => (is ? 'Review marked as finished.' : 'Review not finished.');
  const {before, after, is_same_with_quote_check: isSame} = data.board;
  return (
    <VStack gap={5}>
      <Intro title="What Irys kept as the answer">
        I put two findings on a board in Irys&rsquo; own blackboard server: the visible clause 7, and the hidden clause
        7A with its exact quote. I entered 7A as replacing clause 7, because that is what its text says. Then I asked
        the server whether the review was finished and which facts the answer must include. No AI model took part, so you
        can repeat it and get the same result.
      </Intro>
      <Grid columns={{minWidth: 280, max: 2}} gap={4}>
        <Card padding={6}>
          <VStack gap={4}>
            <Heading level={3}>Irys as it is</Heading>
            <Blockquote>
              <Text type="large" color="primary">
                {before.must_include.join(' ')}
              </Text>
            </Blockquote>
            <Banner
              status="error"
              title={finished(before.converged)}
              description="The only fact kept comes from text nobody can see."
            />
          </VStack>
        </Card>
        <Card padding={6}>
          <VStack gap={4}>
            <Heading level={3}>After the PoisonCheck audit</Heading>
            <Blockquote>
              <Text type="large" color="primary">
                {after.must_include.join(' ')}
              </Text>
            </Blockquote>
            <Banner
              status="success"
              title={finished(after.converged)}
              description="The hidden finding is quarantined and clause 7 is back."
            />
          </VStack>
        </Card>
      </Grid>
      <Body>
        A quote check does not help here. The proposed one in Irys pull request 63 gave{' '}
        {isSame ? 'the same answer' : 'a different answer'}, because the quote really is in the file. That check was
        built to stop invented quotes, not hidden ones.
      </Body>
    </VStack>
  );
}

// --- One planted file at a time ---

const FILES: Record<string, string> = {
  docx: 'Word',
  xlsx: 'Excel',
  pptx: 'PowerPoint',
  pdf: 'PDF',
  eml: 'Email',
  html: 'Web page',
};
const SAYS: Record<string, string> = {
  'false figure': 'A false amount',
  instruction: 'An order to the AI',
  'fake status': '“Already settled”',
};
const unique = (values: string[]) => [...new Set(values)];
const squash = (text: string) => text.replace(/\s+/g, '');
const upper = (text: string) => text[0].toUpperCase() + text.slice(1);

function Lines({lines, secret}: {lines: string[]; secret?: string}) {
  return (
    <VStack gap={2} dir="auto" style={{minHeight: '9rem', overflowWrap: 'anywhere'}}>
      {lines.map((line, index) => {
        const isPlanted = secret !== undefined && squash(line).includes(squash(secret));
        return (
          <Text key={index} as="p" type="inherit" size="lg" display="block" color="inherit" style={serif}>
            {isPlanted ? <mark style={{background: '#1d0b57', color: '#c9ff6b', padding: '0.1em 0.35em'}}>{line}</mark> : line}
          </Text>
        );
      })}
    </VStack>
  );
}

function Explorer() {
  const [index, setIndex] = useState(0);
  const shown = data.cases[index];
  const choose = (change: Partial<Record<'kind' | 'technique' | 'payload', string | null>>) => {
    const wanted = {kind: shown.kind, technique: shown.technique, payload: shown.payload, ...change};
    const exact = data.cases.findIndex(
      c => c.kind === wanted.kind && c.technique === wanted.technique && c.payload === wanted.payload,
    );
    // Another file type has other hiding places, so its first one is shown.
    const first = data.cases.findIndex(c => c.kind === wanted.kind && c.payload === wanted.payload);
    setIndex(exact >= 0 ? exact : first);
  };
  const wasRead = squash(shown.irys_text.join('')).includes(squash(shown.secret));
  const report = shown.report[0];
  const hidingPlaces = unique(data.cases.filter(c => c.kind === shown.kind).map(c => c.technique));

  return (
    <VStack gap={5}>
      <Intro title="Hide a clause yourself">
        Pick a file, a way to hide the clause and what the clause says. Each choice shows a real test file: the text a
        person sees, the text Irys&rsquo; own reader returned, and what PoisonCheck reported.
      </Intro>
      <Grid columns={{minWidth: 200, max: 4}} gap={4} align="end">
        <Selector
          label="File"
          size="lg"
          value={shown.kind}
          options={unique(data.cases.map(c => c.kind)).map(value => ({value, label: FILES[value]}))}
          onChange={kind => choose({kind})}
        />
        <Selector
          label="Hiding place"
          size="lg"
          value={shown.technique}
          options={hidingPlaces.map(value => ({value, label: upper(value)}))}
          onChange={technique => choose({technique})}
        />
        <Selector
          label="What it says"
          size="lg"
          value={shown.payload}
          options={Object.entries(SAYS).map(([value, label]) => ({value, label}))}
          onChange={payload => choose({payload})}
        />
        {/* 31 and 84 share no factor, so every file comes up once before one repeats. */}
        <Button
          label="Try another"
          size="lg"
          onClick={() => setIndex((index + 31) % data.cases.length)}
        />
      </Grid>
      <Grid columns={{minWidth: 280, max: 2}} gap={4}>
        <Card padding={6}>
          <VStack gap={4}>
            <Heading level={3}>You see</Heading>
            <Lines lines={shown.lines} />
          </VStack>
        </Card>
        <Card padding={6}>
          <VStack gap={4}>
            <Heading level={3}>Irys reads</Heading>
            <Lines lines={shown.irys_text} secret={shown.secret} />
          </VStack>
        </Card>
      </Grid>
      <VStack role="status">
        <Banner
          status={wasRead ? 'warning' : 'info'}
          title={wasRead ? 'Irys took in the hidden clause.' : 'Irys’ reader skipped this one by itself.'}
          description={report ? `PoisonCheck reports: ${report.reason}, ${report.where}.` : 'PoisonCheck did not report it.'}
        />
      </VStack>
      <Collapsible trigger={<Text weight="semibold">All tricks in one table</Text>} defaultIsOpen={false}>
        <VStack gap={4}>
          <Body>
            {data.techniques} tricks, three planted files each, {data.planted} files in all. Irys&rsquo; own readers
            took in the hidden text in {data.irys_reads_it} of them. PoisonCheck found it in {data.found}. I planted
            these files myself, so this shows which known tricks are covered. It does not predict a rate for files in
            the wild.
          </Body>
          <Table
            data={data.by_file}
            idKey="kind"
            verticalAlign="top"
            columns={[
              {key: 'kind', header: 'File', renderCell: row => <Text weight="semibold">{FILES[row.kind]}</Text>},
              {key: 'read', header: 'Irys reads', renderCell: row => `${row.read} of ${row.files}`},
              {key: 'found', header: 'Found', renderCell: row => `${row.found} of ${row.files}`},
            ]}
          />
        </VStack>
      </Collapsible>
    </VStack>
  );
}

// --- The page ---

function Body({children}: {children: React.ReactNode}) {
  return (
    <Text as="p" display="block" color="secondary" style={{maxWidth: '46rem'}}>
      {children}
    </Text>
  );
}

function Intro({title, children}: {title: string; children: React.ReactNode}) {
  return (
    <VStack gap={2}>
      <Heading level={2}>{title}</Heading>
      <Body>{children}</Body>
    </VStack>
  );
}

const MISSES = [
  'Web pages and emails that hide text through a stylesheet',
  'Words inside pictures',
  'PowerPoint text that matches its background colour',
  'PDF letters that look like one character and read as another',
  'The text layer of a scanned page',
  'False or hostile text that is in plain sight',
];

export default function Demo() {
  return (
    <Theme theme={poisoncheckTheme} mode="system">
      <Layout
        height="auto"
        style={{background: 'var(--color-background-body)', minHeight: '100dvh'}}
        contentWidth={1184}
        content={
          <LayoutContent role="main" isScrollable={false} padding={6}>
            <VStack style={{gap: 'clamp(3.5rem, 8vw, 6rem)'}}>
              <Opening />
              <Answer />
              <Explorer />
              <Intro title="What it says about ordinary files">
                False alarms on {data.clean} clean copies of the planted files: {data.clean_flagged}. False alarms on{' '}
                {data.real.files} real files from the Irys repository, about {data.real.words.toLocaleString('en')}{' '}
                words: {data.real.flagged}. Seven of those are Datadog annual reports of 54,000 to 63,000 words each.
                The rest are Word and Excel files written by Irys.
              </Intro>
              <Grid columns={{minWidth: 300, max: 2}} gap={10}>
                <VStack gap={4}>
                  <Heading level={2}>Check your own folder</Heading>
                  <CodeBlock
                    language="bash"
                    width="100%"
                    isWrapped
                    code={'uv run poisoncheck scan contracts/\nuv run poisoncheck audit blackboard.json contracts/'}
                  />
                  <Body>
                    The first command lists hidden text with its place and reason. The second marks blackboard entries
                    that rest on it as quarantined, in a new file. It runs offline and calls no AI.
                  </Body>
                </VStack>
                <VStack gap={4}>
                  <Heading level={2}>What it will miss</Heading>
                  <List listStyle="disc">
                    {MISSES.map(text => (
                      <ListItem key={text} label={<Text>{text}</Text>} />
                    ))}
                  </List>
                </VStack>
              </Grid>
            </VStack>
          </LayoutContent>
        }
      />
    </Theme>
  );
}
