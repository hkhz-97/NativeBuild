CREATE TABLE sales (
  id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  cents integer NOT NULL CHECK (cents >= 0),
  quantity integer NOT NULL CHECK (quantity >= 0)
);
