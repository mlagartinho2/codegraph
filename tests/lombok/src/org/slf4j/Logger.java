package org.slf4j;

/** Stand-in for slf4j, so the fixture needs no jar besides Lombok. */
public interface Logger {
    void info(String msg, Object arg);
}
