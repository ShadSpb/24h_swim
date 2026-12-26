import { afterEach, describe, expect, it, vi } from 'vitest';
import { RemoteAuthApi } from '@/lib/api/remoteApi';
import { getSessionToken, setSessionToken } from '@/lib/api/sessionManager';
import { StorageConfig } from '@/lib/api/types';
import { generateCompetitionFullLogCSV } from '@/lib/utils/pdfGenerator';
import { generateHumanPassword } from '@/lib/utils/password';
import { Competition, Swimmer, Team } from '@/types';

afterEach(() => vi.unstubAllGlobals());

describe('logout', () => {
  const api = new RemoteAuthApi({ type: 'remote', baseUrl: 'https://api.test', endpoints: {} } as StorageConfig);

  it('revokes the token on the server and forgets it locally', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response('{"success":true}'));
    vi.stubGlobal('fetch', fetchMock);
    setSessionToken('tok');
    await api.logout();
    expect(fetchMock.mock.calls[0][0]).toBe('https://api.test/auth/logout');
    expect(fetchMock.mock.calls[0][1].headers.Authorization).toBe('Bearer tok');
    expect(getSessionToken()).toBeNull();
  });

  it('still logs out locally when the server is unreachable', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
    setSessionToken('tok');
    await api.logout();
    expect(getSessionToken()).toBeNull();
  });
});

describe('CSV export', () => {
  const firstCell = (name: string): string => {
    const uri = generateCompetitionFullLogCSV(
      {} as Competition,
      [{ id: 't', name: 'Team' } as Team],
      [{ id: 's', name } as Swimmer],
      [{ id: 'l', competitionId: 'c', teamId: 't', swimmerId: 's', refereeId: 'r', laneNumber: 1, lapNumber: 1, timestamp: '2030-01-01T00:00:00Z' }],
    );
    return decodeURIComponent(uri).split('\r\n')[1].split(',Team,')[1];
  };

  it.each(['=1+1', '+cmd', '-2+A1', '@SUM(A1)', '\t=1'])('defuses the formula %j', (name) => {
    expect(firstCell(name).replace(/^"/, '')).toMatch(/^'/);
  });

  it.each(['Anna', '+49 (0)30-123', '-5'])('leaves %j alone', (name) => {
    expect(firstCell(name).startsWith(name)).toBe(true);
  });
});

it('generates long passwords without Math.random', () => {
  const random = vi.spyOn(Math, 'random');
  expect(generateHumanPassword()).toMatch(/^([A-Z][a-z]+){2}-([A-Z][a-z]+){2}-\d{4}$/);
  expect(random).not.toHaveBeenCalled();
});
