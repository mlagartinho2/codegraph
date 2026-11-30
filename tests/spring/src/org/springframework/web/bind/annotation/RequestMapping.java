package org.springframework.web.bind.annotation;

// Stand-in for the real annotation so the test runs without Spring jars.
public @interface RequestMapping {
    String[] value() default {};
    String[] path() default {};
    RequestMethod[] method() default {};
}
