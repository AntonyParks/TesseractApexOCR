export default function Loading() {
  return (
    <>
      <div className="skeleton" style={{ height: 28, width: 220, marginBottom: "1.25rem" }} />
      <div className="table-wrap" style={{ padding: "0.5rem 0.8rem" }}>
        {Array.from({ length: 12 }).map((_, i) => (
          <div
            key={i}
            className="skeleton"
            style={{ height: 16, margin: "0.55rem 0", opacity: 1 - i * 0.05 }}
          />
        ))}
      </div>
    </>
  );
}
