import IframePage from "../components/IframePage";

/**
 * Bilheteria Digital homepage (SUPERCOPA REI 2027 event page, static HTML,
 * external links removed, custom ticket JS). Lives at "/";
 * access is logged by VisitTracker -> POST /api/visits.
 */
export default function Home() {
  return (
    <IframePage
      src="/home.html"
      title="Bilheteria Digital"
      testId="home-iframe"
      showLoader={false}
    />
  );
}
