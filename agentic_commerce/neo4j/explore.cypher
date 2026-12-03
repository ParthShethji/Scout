// User behavior subgraph
MATCH (u:User {id:'user_demo'})-[e:PURCHASED|VIEWED]->(p:Product)
RETURN u,e,p LIMIT 50;

// Positive review evidence restricted to one category
MATCH (:User {id:'user_demo'})-[:WROTE]->(r:Review)-[:ABOUT]->(p:Product)
MATCH (p)-[:IN_CATEGORY]->(:Category {id:'phones'})
MATCH (r)-[m:MENTIONS]->(a:Attribute)
WHERE r.rating >= 4 AND m.sentiment > 0
RETURN p.title,r.rating,a.name,m.sentiment,m.confidence;

// Find the agent for a known offer
MATCH (p:Product {id:'product_0000_0'})<-[:SELLS]-(a:MarketplaceAgent)
MATCH (a)-[:OPERATES_IN]->(region:Region {id:'IN'})
MATCH (v:Vendor)-[:SUPPLIED_BY]->(a)
MATCH (p)-[:SOLD_BY]->(v)
OPTIONAL MATCH (a)-[:HAS_POLICY]->(policy:Policy)
RETURN p,a,v,region,collect(policy) AS policies;
