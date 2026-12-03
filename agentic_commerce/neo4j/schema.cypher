// Optional indexes for exploration. The default notebook uses its NumPy/BM25 indexes.
CREATE INDEX product_condition_price IF NOT EXISTS
FOR (p:Product) ON (p.condition, p.price);
CREATE INDEX category_name IF NOT EXISTS FOR (c:Category) ON (c.name);
CREATE INDEX attribute_name IF NOT EXISTS FOR (a:Attribute) ON (a.name);
CREATE INDEX region_id IF NOT EXISTS FOR (r:Region) ON (r.id);
CREATE FULLTEXT INDEX product_text IF NOT EXISTS
FOR (p:Product) ON EACH [p.title, p.description];
// Execute after the notebook writes 384-dimensional semantic embeddings.
CREATE VECTOR INDEX product_embedding IF NOT EXISTS
FOR (p:Product) ON (p.embedding)
OPTIONS {indexConfig: {`vector.dimensions`: 384, `vector.similarity_function`: 'cosine'}};
CREATE VECTOR INDEX attribute_embedding IF NOT EXISTS
FOR (a:Attribute) ON (a.embedding)
OPTIONS {indexConfig: {`vector.dimensions`: 384, `vector.similarity_function`: 'cosine'}};
