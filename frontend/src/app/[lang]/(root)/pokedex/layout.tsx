import SourceLanguageNote from '../../../../components/layout/SourceLanguageNote';
import { serverRequest } from '../../../../lib/serverApi';
import PokedexPage from '../../../../features/pokemon/pages/PokedexPage';
import type { PokemonPage } from '../../../../features/pokemon/types';
import type { ReactNode } from 'react';
import RouteBoundary from '../../../../components/layout/RouteBoundary';

async function PokedexContent({ children }: { children: ReactNode }) {
  const initialPage = await serverRequest<PokemonPage>('/pokemon?limit=100&offset=0').catch(() => null);
  return <><PokedexPage initialPage={initialPage}>{children}</PokedexPage><SourceLanguageNote /></>;
}

export default function PokedexLayout({ children }: { children: ReactNode }) {
  return <RouteBoundary><PokedexContent>{children}</PokedexContent></RouteBoundary>;
}
