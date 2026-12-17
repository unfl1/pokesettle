import { post, request } from '../../lib/apiClient';
import type { DiscoveryResult, PokemonDetail, PokemonPage } from './types';

export const pokemonApi = {
  pokemon: (q = '', offset = 0, regulationId?: string) =>
    request<PokemonPage>(
      `/pokemon?limit=100&offset=${offset}${q ? `&q=${encodeURIComponent(q)}` : ''}${regulationId ? `&regulationId=${encodeURIComponent(regulationId)}` : ''}`,
    ),
  detail: (id: string) =>
    request<PokemonDetail>(`/pokemon/${encodeURIComponent(id)}`),
  discover: (query: string, offset = 0, regulationId?: string) =>
    post<DiscoveryResult>('/pokemon/search', { query, limit: 100, offset, regulationId }),
};
